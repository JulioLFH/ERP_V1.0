"""v1.117.64: los correos del ERP llevan solo remitente y destinatarios, sin «responder a» (Reply-To)."""
from types import SimpleNamespace
from unittest.mock import patch

from django.core import mail
from django.core.mail import get_connection
from django.test import TestCase

from core import correo
from core.models import Empresa

CFG = SimpleNamespace(remitente='soporte@ceiba.test', usuario='soporte@ceiba.test', nombre_remitente='',
                      servidor='smtp.ceiba.test', puerto=587, clave='', seguridad='TLS', copia='')


class CorreoSinResponderATest(TestCase):
    def test_el_correo_de_la_empresa_no_va_como_responder_a(self):
        Empresa.objects.create(ruc='20100000001', razon_social='ROTONDA PRUEBA S.A.C.', email='empresa@gmail.test')
        local = get_connection('django.core.mail.backends.locmem.EmailBackend')
        with patch.object(correo, 'configuracion', return_value=(CFG, 'ceiba')), \
                patch.object(correo, 'get_connection', return_value=local):
            correo.enviar_simple(['usuario@cliente.test'], 'Recuperación de contraseña', 'Su código es 123456.')
        m = mail.outbox[-1]
        self.assertEqual(m.reply_to, [])
        self.assertNotIn('Reply-To', m.message())
        self.assertIn('soporte@ceiba.test', m.from_email)
        self.assertEqual(m.to, ['usuario@cliente.test'])
