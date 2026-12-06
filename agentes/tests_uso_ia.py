"""v1.117.65: consumo de las IAs del ERP (lectura de comprobantes y CRM) en agentes.UsoIA, para el panel de servicios."""
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase

from core import auditoria
from finanzas import comprobantes as cp
from ventas import crm_ia

from . import uso
from .models import UsoIA

CFG_CP = SimpleNamespace(ia_api_key='clave-prueba', ia_modelo='claude-opus-5-5')
CFG_CRM = SimpleNamespace(ia_api_key='clave-prueba', ia_modelo='openai/gpt-oss-120b', ia_activa=True)


def respuesta_claude(stop='end_turn', texto='{"es_comprobante": true}'):
    return SimpleNamespace(
        model='claude-opus-5-5', stop_reason=stop, content=[SimpleNamespace(type='text', text=texto)],
        usage=SimpleNamespace(input_tokens=1000, output_tokens=200, cache_read_input_tokens=100,
                              cache_creation_input_tokens=0))


def cliente(respuesta=None, error=None):
    c = MagicMock()
    if error:
        c.beta.messages.create.side_effect = error
    else:
        c.beta.messages.create.return_value = respuesta
    return c


class UsoIATest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('rendidor')
        self.addCleanup(setattr, auditoria._local, 'usuario', None)

    def test_lectura_de_comprobante_registra_tokens_y_costo(self):
        with patch('anthropic.Anthropic', return_value=cliente(respuesta_claude())):
            cp._llamar_claude(b'\x89PNG', 'image/png', CFG_CP, usuario=self.user)
        u = UsoIA.objects.get()
        self.assertEqual((u.funcion, u.proveedor, u.modelo, u.ok), ('comprobantes', 'anthropic', 'claude-opus-5-5', True))
        self.assertEqual((u.tokens_entrada, u.tokens_salida), (1100, 200))  # la lectura de caché va en la entrada
        self.assertEqual(u.costo_usd, D('0.008020'))  # (1000×4 + 200×20 + 100×0.20) / 1 000 000
        self.assertEqual(u.usuario, self.user)

    def test_lectura_que_falla_tambien_se_registra(self):
        with patch('anthropic.Anthropic', return_value=cliente(error=RuntimeError('sin conexión'))):
            with self.assertRaises(RuntimeError):
                cp._llamar_claude(b'\x89PNG', 'image/png', CFG_CP)
        u = UsoIA.objects.get()
        self.assertFalse(u.ok)
        self.assertIn('sin conexión', u.error)
        self.assertEqual((u.tokens_entrada, u.costo_usd), (0, D('0')))

    def test_imagen_rechazada_cuenta_tokens_y_no_sale_bien(self):
        with patch('anthropic.Anthropic', return_value=cliente(respuesta_claude(stop='refusal'))):
            with self.assertRaises(cp.ErrorLectura):
                cp._llamar_claude(b'\x89PNG', 'image/png', CFG_CP)
        u = UsoIA.objects.get()
        self.assertFalse(u.ok)
        self.assertEqual(u.tokens_salida, 200)

    def test_crm_registra_cada_funcion_con_el_precio_de_groq(self):
        datos = {'choices': [{'message': {'content': 'OK'}}], 'usage': {'prompt_tokens': 1000, 'completion_tokens': 500}}
        auditoria._local.usuario = self.user  # el usuario de la sesión, sin pasarlo
        with patch.object(crm_ia, '_pedir', return_value=datos):
            self.assertEqual(crm_ia.probar(CFG_CRM), 'OK')
        u = UsoIA.objects.get()
        self.assertEqual((u.funcion, u.proveedor, u.modelo), ('crm_probar', 'groq', 'openai/gpt-oss-120b'))
        self.assertEqual((u.tokens_entrada, u.tokens_salida), (1000, 500))
        self.assertEqual(u.costo_usd, D('0.000685'))  # (1000×0.33 + 500×0.71) / 1 000 000
        self.assertEqual(u.usuario, self.user)

    def test_crm_extraer_y_sugerir(self):
        datos = {'choices': [{'message': {'content': '{"telefono": "", "empresa": "", "ruc": "", "interes": ""}'}}],
                 'usage': {'prompt_tokens': 10, 'completion_tokens': 5}}
        with patch.object(crm_ia, '_pedir', return_value=datos):
            crm_ia.extraer('Quiero una cotización', cfg=CFG_CRM)
            crm_ia.sugerir([(True, 'Hola')], 'mensaje', cfg=CFG_CRM)
        self.assertEqual(sorted(UsoIA.objects.values_list('funcion', flat=True)), ['crm_extraer', 'crm_sugerir'])
        self.assertIsNone(UsoIA.objects.first().usuario)  # webhook o sin sesión: sin usuario

    def test_crm_con_error_se_registra_sin_tokens(self):
        with patch.object(crm_ia, '_pedir', side_effect=crm_ia.ErrorIA('La clave de Groq no es válida.')):
            with self.assertRaises(crm_ia.ErrorIA):
                crm_ia.probar(CFG_CRM)
        u = UsoIA.objects.get()
        self.assertEqual((u.ok, u.error, u.tokens_entrada), (False, 'La clave de Groq no es válida.', 0))

    def test_registrar_nunca_hace_fallar_la_funcion(self):
        with patch.object(UsoIA.objects, 'create', side_effect=RuntimeError('base caída')), \
                self.assertLogs('agentes.uso', 'WARNING'):
            uso.registrar('crm_probar', 'groq', 'openai/gpt-oss-120b', 10, 5)
        datos = {'choices': [{'message': {'content': 'OK'}}]}
        with patch.object(crm_ia, '_pedir', return_value=datos), \
                patch.object(UsoIA.objects, 'create', side_effect=RuntimeError('base caída')):
            self.assertEqual(crm_ia.probar(CFG_CRM), 'OK')

    def test_modelo_de_groq_sin_precio_cuesta_cero(self):
        self.assertEqual(uso.costo('groq', 'llama-otro', 1000, 1000), D('0'))
        self.assertEqual(uso.costo('anthropic', 'claude-haiku-5-5-20261001', 1_000_000, 0), D('0.100000'))
