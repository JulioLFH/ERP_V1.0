"""v1.117.65: registro del consumo de las IAs del ERP (UsoIA) para el panel de servicios de Ceiba.

Registrar nunca hace fallar la función que usó la IA: cualquier problema solo queda en el log. Solo se guardan cifras
(tokens, costo estimado, si salió bien): nunca el texto enviado ni la respuesta."""
import logging
from decimal import Decimal

log = logging.getLogger(__name__)
MILLON = Decimal('1000000')
# Groq, US$ por millón de tokens (entrada, salida), según console.groq.com/docs/models (diciembre 2026)
PRECIOS_GROQ = {'openai/gpt-oss-120b': (Decimal('0.33'), Decimal('0.71')),
                'openai/gpt-oss-20b': (Decimal('0.17'), Decimal('0.36'))}


def costo(proveedor, modelo, entrada=0, salida=0, lectura=0, escritura=0):
    """Costo estimado en US$ (6 decimales). Un modelo de Groq que no está en la tabla cuenta como 0."""
    if proveedor == 'anthropic':
        from .motor import PRECIOS
        clave = next((k for k in PRECIOS if (modelo or '').startswith(k)), 'claude-opus-5-5')  # también con fecha
        p_ent, p_sal, p_lec, p_esc = PRECIOS[clave]
        total = entrada * p_ent + salida * p_sal + lectura * p_lec + escritura * p_esc
    else:
        p_ent, p_sal = PRECIOS_GROQ.get(modelo, (Decimal('0'), Decimal('0')))
        total = entrada * p_ent + salida * p_sal
    return (total / MILLON).quantize(Decimal('0.000001'))


def _usuario(usuario):
    if usuario is None:
        from core.auditoria import usuario_actual
        usuario = usuario_actual()
    return usuario if getattr(usuario, 'pk', None) and getattr(usuario, 'is_authenticated', False) else None


def registrar(funcion, proveedor, modelo, entrada=0, salida=0, lectura=0, escritura=0, ok=True, error='',
              usuario=None):
    """Guarda una llamada a la IA. Los tokens de caché de Anthropic se suman a la entrada (y al costo con su precio)."""
    try:
        from django.db import transaction

        from .models import UsoIA
        with transaction.atomic():  # punto de guardado: si falla, no deja inservible la transacción de quien llama
            UsoIA.objects.create(
                funcion=funcion, proveedor=proveedor, modelo=(modelo or '')[:60],
                tokens_entrada=int(entrada or 0) + int(lectura or 0) + int(escritura or 0),
                tokens_salida=int(salida or 0),
                costo_usd=costo(proveedor, modelo, int(entrada or 0), int(salida or 0), int(lectura or 0),
                                int(escritura or 0)),
                ok=ok, error=' '.join(str(error or '').split())[:200], usuario=_usuario(usuario))
    except Exception:  # noqa: BLE001 — el registro nunca debe frenar la función
        log.warning('No se pudo registrar el uso de IA (%s)', funcion, exc_info=True)


def registrar_anthropic(funcion, respuesta, modelo, ok=True, error='', usuario=None):
    """Con la respuesta de la API de Claude (usa el modelo que respondió, por si entró el respaldo del servidor)."""
    try:
        u = respuesta.usage
        registrar(funcion, 'anthropic', getattr(respuesta, 'model', '') or modelo, u.input_tokens or 0,
                  u.output_tokens or 0, getattr(u, 'cache_read_input_tokens', 0) or 0,
                  getattr(u, 'cache_creation_input_tokens', 0) or 0, ok=ok, error=error, usuario=usuario)
    except Exception:  # noqa: BLE001
        log.warning('No se pudo registrar el uso de IA (%s)', funcion, exc_info=True)
