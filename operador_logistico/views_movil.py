"""App del operador en el celular: una acción por pantalla («Escanear» y luego «Confirmar»), letra grande, nada que
digitar (salvo el DNI de quien recibe y la guía que no se puede escanear, v1.117.33), verde con sonido si está bien y rojo con el motivo si no, y sin señal guarda
todo en el teléfono y lo envía al volver la conexión."""
from datetime import datetime

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from core.permisos import puede
from core.sustentos import ErrorSustento

from . import servicios as srv
from .models import TIPOS_CARGA
from .xml_guias import ErrorXML


def _json(datos, status=200):
    return JsonResponse(datos, status=status, json_dumps_params={'ensure_ascii': False})


@login_required
def movil(request):
    datos = {
        'usuario': request.user.get_full_name() or request.user.username,
        # v1.117.27: lo primero son sus solicitudes de recojo; los demás pasos van en «Otras tareas»
        'solicitudes': srv.solicitudes_por_recoger(request.user),
        'recojo': srv.PASOS['RECOJO'],
        'pasos': [{'clave': k, 'nombre': v} for k, v in srv.PASOS.items() if k != 'RECOJO'],
        'pide_foto': srv.PIDE_FOTO,
        'al_llegar': srv.AL_LLEGAR,  # v1.117.23: al recibir en destino, a reparto o a custodia
        'al_entregar': srv.AL_ENTREGAR, 'fotos_entrega': srv.FOTOS_ENTREGA,  # v1.117.59
        'tipos_carga': [{'clave': k, 'nombre': n} for k, n in TIPOS_CARGA],  # v1.117.59: también sin señal
        'despachos': srv.despachos_listos(),  # v1.117.59: listos para su guía remitente
        'puede': puede(request.user, 'operador_logistico.operar'),
        'urls': {'pendientes': reverse('operador_logistico:movil_pendientes'),
                 'verificar': reverse('operador_logistico:movil_verificar'),
                 'registrar': reverse('operador_logistico:movil_registrar'),
                 'salida': reverse('operador_logistico:movil_salida'),
                 'terminar': reverse('operador_logistico:movil_terminar'),
                 'quitar': reverse('operador_logistico:movil_quitar'),
                 'despacho': reverse('operador_logistico:movil_despacho'),  # v1.117.59
                 'emitir_grr': reverse('operador_logistico:movil_emitir_grr'),
                 'sistema': reverse('operador_logistico:tablero')},
    }
    # v1.117.15: la ruta de recojo de hoy del operador, en orden y con el botón de Google Maps
    from . import rutas as rr
    ruta, paradas, google, entregas = rr.ruta_del_operador(request.user), [], '', []
    if ruta is not None:
        paradas = [rr.detalle(s) for s in ruta.paradas_en_orden()]
        google = rr.enlace_google(ruta, paradas)
        entregas = rr.entregas(paradas)
    return render(request, 'operador_logistico/movil.html', {
        'datos': datos, 'version': settings.ERP_VERSION, 'ruta': ruta, 'paradas': paradas, 'google': google, 'entregas': entregas,
        'hechas': sum(1 for d in paradas if d['sol'].estado != 'ASIGNADO')})


@login_required
@require_GET
def pendientes(request):
    paso = request.GET.get('paso', '')
    sol = _solicitud(request.GET)
    return _json({'paso': paso, 'items': srv.pendientes(request.user, paso, sol, _destino(request.GET)),
                  **_recojo(request.user, paso, sol)})


def _destino(datos):
    """v1.117.31: el destino que el operador eligió en el recojo («DEPARTAMENTO|PROVINCIA»), o None."""
    valor = datos.get('grupo_destino')
    return None if valor is None else valor[:130]


def _solicitud(datos):
    """v1.117.27: la solicitud de recojo que el operador eligió en el celular."""
    from .models import SolicitudRecojo
    valor = datos.get('solicitud', '')
    return SolicitudRecojo.objects.select_related('cliente').filter(pk=valor).first() if valor.isdigit() else None


def _recojo(usuario, paso, sol=None):
    """v1.117.20: la solicitud que el operador está recogiendo guía por guía, para el botón «Terminar recojo».
    v1.117.27: la que eligió en el celular, con su avance, para «Escanear la siguiente» o «Finalizar»."""
    if paso != 'RECOJO':
        return {}
    if sol is not None:
        return {'recojo': srv.avance_recojo(sol)}
    return {'recojo': srv.recojo_abierto(srv.solicitud_en_recojo(usuario))}


def _ident(request):
    valor = request.POST.get('id', '')
    return int(valor) if valor.isdigit() else None


@login_required
@require_POST
def verificar(request):
    sol = _solicitud(request.POST)
    try:
        info = srv.verificar(request.user, request.POST.get('paso', ''), request.POST.get('qr', ''), _ident(request),
                             sol, _destino(request.POST))
    except srv.ErrorOperador as exc:
        return _json({'ok': False, 'repetida': exc.repetida, 'mensaje': str(exc),
                      **_recojo(request.user, request.POST.get('paso', ''), sol)})
    return _json({'ok': True, **info})


def _cuando(texto):
    """Hora en que el operador escaneó (si el envío se demoró por falta de señal). Nunca en el futuro."""
    try:
        valor = datetime.fromisoformat((texto or '').replace('Z', '+00:00'))
    except ValueError:
        return None
    if timezone.is_naive(valor):
        valor = timezone.make_aware(valor)
    ahora = timezone.now()
    return valor if valor <= ahora else ahora


@login_required
@require_POST
def registrar(request):
    if not puede(request.user, 'operador_logistico.operar'):
        raise PermissionDenied
    P = request.POST
    sol = _solicitud(P)
    if P.get('manual'):
        return _guia_manual(request, P, sol)
    try:
        mensaje = srv.registrar(request.user, P.get('paso', ''), P.get('qr', ''), _ident(request),
                                request.FILES.get('foto'), P.get('dni', ''), P.get('firma', ''), P.get('latitud'),
                                P.get('longitud'), _cuando(P.get('cuando')), P.get('destino', ''), P.get('numero', ''),
                                sol, _destino(P), P.get('bultos', ''), P.get('cargas', ''), P.get('peso', ''),
                                _llegada(P), request.FILES.getlist('fotos'))
    except srv.ErrorOperador as exc:
        # un envío repetido (se reintentó sin señal) ya quedó registrado: para el celular está bien
        return _json({'ok': exc.repetida, 'repetida': exc.repetida, 'mensaje': str(exc), 'id_local': P.get('id_local'),
                      **_recojo(request.user, P.get('paso', ''), _fresca(sol))})
    except (ErrorSustento, ErrorXML) as exc:
        return _json({'ok': False, 'mensaje': str(exc), 'id_local': P.get('id_local')})
    return _json({'ok': True, 'mensaje': mensaje, 'id_local': P.get('id_local'),
                  **_recojo(request.user, P.get('paso', ''), _fresca(sol))})


def _guia_manual(request, P, sol):
    """v1.117.33: la guía que no se puede escanear, llenada a mano en el celular (también desde la cola sin señal)."""
    import json
    try:
        m = json.loads(P.get('manual') or '{}')
        if not isinstance(m, dict):
            raise ValueError
    except ValueError:
        return _json({'ok': False, 'mensaje': 'No llegaron los datos de la guía.', 'id_local': P.get('id_local')})
    if m.get('sin_guia'):  # v1.117.45: el cliente no tiene guía: se recoge igual, pendiente de su guía
        try:
            guia = srv.recoger_sin_guia(request.user, sol, m.get('bultos'), m.get('peso'), m.get('contenido', ''),
                                        _destino(P), m.get('ubigeo', ''), m.get('direccion', ''), P.get('latitud'),
                                        P.get('longitud'), _cuando(P.get('cuando')), P.get('id_local', '')[:40])
        except srv.ErrorOperador as exc:
            return _json({'ok': exc.repetida, 'repetida': exc.repetida, 'mensaje': str(exc),
                          'id_local': P.get('id_local'), **_recojo(request.user, 'RECOJO', _fresca(sol))})
        sol = _fresca(sol)
        return _json({'ok': True, 'mensaje': f'Recogida sin guía: {guia.numero_completo} · {guia.bultos} bulto(s). '
                                             f'La guía la emite logística (guía transportista del recojo) · '
                                             f'{srv.texto_avance(sol)}', 'id_local': P.get('id_local'),
                      **_recojo(request.user, 'RECOJO', sol)})
    try:
        guia, _ = srv.registrar_guia_manual(
            request.user, sol, m.get('serie', ''), m.get('numero', ''), m.get('bultos'), m.get('peso'), _destino(P),
            m.get('ruc', ''), m.get('ubigeo', ''), m.get('direccion', ''), m.get('destinatario_doc', ''),
            m.get('destinatario', ''), m.get('fecha', ''), P.get('latitud'), P.get('longitud'),
            _cuando(P.get('cuando')), celular=True)
    except srv.ErrorOperador as exc:
        return _json({'ok': exc.repetida, 'repetida': exc.repetida, 'mensaje': str(exc), 'id_local': P.get('id_local'),
                      **_recojo(request.user, 'RECOJO', _fresca(sol))})
    sol = _fresca(sol)
    return _json({'ok': True, 'mensaje': f'Recogida: guía {guia.numero_completo} (llenada a mano) · '
                                         f'{srv.texto_avance(sol)}', 'id_local': P.get('id_local'),
                  **_recojo(request.user, 'RECOJO', sol)})


def _llegada(P):
    """v1.117.59: el punto de llegada de la guía transportista que el operador confirmó o editó al recoger (o None si
    el celular no lo envió: versión anterior de la app o guardado sin señal)."""
    if P.get('llegada_ok') not in ('0', '1'):
        return None
    return {'ubigeo': P.get('llegada_ubigeo', '').strip()[:6], 'direccion': P.get('llegada_direccion', '')[:250],
            'confirmada': P.get('llegada_ok') == '1'}


def _fresca(sol):
    if sol is None:
        return None
    sol.refresh_from_db()
    return sol


@login_required
@require_POST
def terminar_recojo(request):
    """v1.117.20: el operador cierra el recojo de la solicitud aunque falte escanear alguna guía (el bulto no estaba)."""
    if not puede(request.user, 'operador_logistico.operar'):
        raise PermissionDenied
    from .models import SolicitudRecojo
    P = request.POST
    sol = SolicitudRecojo.objects.filter(pk=P.get('solicitud') or 0).first() if (P.get('solicitud') or '').isdigit()         else None
    if sol is None:
        return _json({'ok': False, 'mensaje': 'Esa solicitud ya no está en la lista.'})
    try:
        sol, faltan = srv.terminar_recojo(request.user, sol, P.get('latitud'), P.get('longitud'), origen='PANTALLA')
    except srv.ErrorOperador as exc:
        return _json({'ok': exc.repetida, 'mensaje': str(exc)})
    texto = f'Recojo de {sol.numero} terminado'
    if faltan:
        texto += f' · sin escanear: {", ".join(g.numero_completo for g in faltan)}'
    return _json({'ok': True, 'mensaje': texto})


@login_required
@require_POST
def quitar_guia(request):
    """v1.117.32: el operador quita la guía que escaneó por error en la solicitud que está recogiendo."""
    if not puede(request.user, 'operador_logistico.operar'):
        raise PermissionDenied
    from .models import GuiaCliente
    P = request.POST
    sol = _solicitud(P)
    guia = GuiaCliente.objects.filter(pk=_ident(request) or 0).select_related('solicitud').first()
    if sol is None or guia is None or guia.solicitud_id != sol.pk:
        return _json({'ok': False, 'mensaje': 'Esa guía ya no está en la solicitud.', **_recojo(request.user, 'RECOJO',
                                                                                                 sol)})
    if sol.estado != 'ASIGNADO':
        return _json({'ok': False, 'mensaje': f'La solicitud {sol.numero} ya se cerró: pida a logística que quite la '
                                              f'guía.'})
    try:
        _, numero = srv.quitar_guia(guia, request.user, origen='ESCANEO')
    except srv.ErrorOperador as exc:
        return _json({'ok': False, 'mensaje': str(exc), **_recojo(request.user, 'RECOJO', _fresca(sol))})
    return _json({'ok': True, 'mensaje': f'Guía {numero} quitada de {sol.numero}',
                  **_recojo(request.user, 'RECOJO', _fresca(sol))})


@login_required
@require_POST
def mi_salida(request):
    """v1.117.16: el operador guarda con el GPS del celular el punto de donde sale (su casa): la ruta se programa desde
    ahí."""
    if not puede(request.user, 'operador_logistico.operar'):
        raise PermissionDenied
    from decimal import Decimal, InvalidOperation
    from .models import OperadorRecojo
    try:
        lat = Decimal(request.POST.get('latitud', '')).quantize(Decimal('0.000001'))
        lon = Decimal(request.POST.get('longitud', '')).quantize(Decimal('0.000001'))
    except (InvalidOperation, ValueError):
        return _json({'ok': False, 'mensaje': 'No llegó la ubicación del celular.'})
    if not (-19 <= lat <= 0 and -82 <= lon <= -68):
        return _json({'ok': False, 'mensaje': 'La ubicación no está en el Perú.'})
    OperadorRecojo.objects.update_or_create(usuario=request.user, defaults={'latitud': lat, 'longitud': lon})
    return _json({'ok': True, 'mensaje': 'Punto de partida guardado: sus rutas de recojo salen de aquí.'})


@login_required
@require_POST
def despacho(request):
    """v1.117.59: el operador finaliza su ruta y la confirma para despacho (sus guías pasan al consolidado)."""
    if not puede(request.user, 'operador_logistico.operar'):
        raise PermissionDenied
    try:
        grupos, n = srv.confirmar_despacho(request.user)
    except srv.ErrorOperador as exc:
        return _json({'ok': False, 'mensaje': str(exc), 'despachos': srv.despachos_listos()})
    destinos = ', '.join(g.destino for g in grupos)
    return _json({'ok': True, 'mensaje': f'{n} guía(s) enviadas a despacho' + (f': {destinos}' if destinos else '')
                  + '. Emita la guía remitente cuando vayan a la agencia.', 'despachos': srv.despachos_listos()})


@login_required
@require_POST
def emitir_grr(request):
    """v1.117.59: la guía remitente consolidada de un destino, con lo confirmado para despacho (una o varias rutas)."""
    if not puede(request.user, 'operador_logistico.operar'):
        raise PermissionDenied
    from .models import Consolidado
    grupo = Consolidado.objects.filter(pk=request.POST.get('grupo') or 0).first()
    try:
        if grupo is None:
            raise srv.ErrorOperador('Ese despacho ya no está.')
        gr = srv.emitir_consolidada(grupo, request.user)
    except srv.ErrorOperador as exc:
        return _json({'ok': False, 'mensaje': str(exc), 'despachos': srv.despachos_listos()})
    return _json({'ok': True, 'mensaje': f'Guía remitente {gr.numero_completo} emitida: {grupo.numero} a {grupo.destino} '
                  f'· {grupo.guias.count()} guía(s). Llévela a {srv.agencia_de(grupo)}.',
                  'despachos': srv.despachos_listos()})
