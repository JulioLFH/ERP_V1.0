"""v1.117.18: el buzón comercial se revisa cada minuto (configurable), se ve a qué hora se revisó y cómo fue, y
«Revisar ahora» lo lee en el momento; dos lecturas del mismo buzón no corren a la vez."""
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from core.management.commands.leer_correo_crm import leer_buzon
from core.tests_v11710 import ImapFalso, _correo
from ventas.models import ConfigCRM, Oportunidad

from .models import SolicitudRecojo
from .tests import Base


class BuzonRevisionTest(Base):
    databases = {'default', 'empresa2'}  # el comando recorre todas las empresas del grupo

    def setUp(self):
        super().setUp()
        cfg = ConfigCRM.actual()
        cfg.correo_activo, cfg.correo_servidor, cfg.correo_puerto = True, 'mail.ceiba-tecnologic.com', 993
        cfg.correo_usuario, cfg.correo_clave = 'jflores@ceiba-tecnologic.com', 'buena'
        cfg.save()
        ImapFalso.correos = {b'1': _correo('Despachos <despachos@cliente.pe>', 'Recojo', 'Bultos: 3'),
                             b'2': _correo('luis@gmail.com', 'Consulta', 'Hola')}
        ImapFalso.leidos = []
        ImapFalso.carpetas, ImapFalso.movidos, ImapFalso.comandos = ['INBOX.Sent'], {}, []
        ImapFalso.capacidades = b'IMAP4rev1 UIDPLUS MOVE'
        p = patch('imaplib.IMAP4_SSL', ImapFalso)
        p.start()
        self.addCleanup(p.stop)

    def leer(self, **extra):
        salida = StringIO()
        call_command('leer_correo_crm', stdout=salida, stderr=StringIO(), **extra)
        return salida.getvalue()

    def test_guarda_hora_y_resultado_y_se_ve_en_pantalla(self):
        self.assertIn('2 oportunidad(es) desde el correo (1 solicitud(es) de recojo)', self.leer())
        cfg = ConfigCRM.actual()
        self.assertEqual(cfg.correo_cada, 1)  # por defecto, cada minuto
        self.assertEqual(cfg.correo_resultado, 'Entraron 1 solicitud(es) de recojo y 1 oportunidad(es)')
        self.assertFalse(cfg.correo_error)
        self.assertIsNone(cfg.correo_leyendo)
        self.assertEqual(cfg.correo_proxima, cfg.correo_revisado + timedelta(minutes=1))
        self.client.force_login(self.admin)
        hora = timezone.localtime(cfg.correo_revisado).strftime('%H:%M')
        for url in (reverse('operador_logistico:solicitudes'), reverse('crm:embudo'), reverse('crm:bandeja')):
            r = self.client.get(url)
            self.assertContains(r, f'a las <b>{hora}</b>', msg_prefix=url)
            self.assertContains(r, 'Revisar ahora', msg_prefix=url)
        self.leer()
        self.assertEqual(ConfigCRM.actual().correo_resultado, 'Sin correos nuevos')

    def test_la_lectura_automatica_respeta_el_intervalo(self):
        ConfigCRM.objects.update(correo_cada=5)
        self.leer(programado=True)
        self.assertEqual(ImapFalso.leidos, [b'1', b'2'])
        ImapFalso.correos[b'3'] = _correo('ana@constructora-sol.pe', 'Cotización', 'Precios')
        self.leer(programado=True)  # aún no pasan los 5 minutos
        self.assertNotIn(b'3', ImapFalso.leidos)
        ConfigCRM.objects.update(correo_revisado=timezone.now() - timedelta(minutes=5))
        self.leer(programado=True)
        self.assertIn(b'3', ImapFalso.leidos)

    def test_revisar_ahora_vuelve_a_la_pantalla(self):
        self.client.force_login(self.admin)
        volver = reverse('operador_logistico:solicitudes')
        r = self.client.post(reverse('crm:revisar_buzon'), {'next': volver}, follow=True)
        self.assertRedirects(r, volver)
        self.assertContains(r, 'Buzón revisado: entraron 1 solicitud(es) de recojo y 1 oportunidad(es).')
        sol = SolicitudRecojo.objects.get(canal='CORREO')
        self.assertEqual(sol.oportunidad.etapa, 'GANADA')  # también en el CRM
        r = self.client.get(reverse('crm:oportunidad', args=[sol.oportunidad_id]))
        self.assertContains(r, f'solicitud de recojo {sol.numero}')
        self.assertContains(self.client.get(reverse('operador_logistico:solicitud', args=[sol.pk])),
                            f'Oportunidad #{sol.oportunidad_id}')
        self.assertTrue(Oportunidad.objects.filter(email='luis@gmail.com').exists())
        r = self.client.post(reverse('crm:revisar_buzon'), {'next': 'https://otro-sitio.com/'})
        self.assertRedirects(r, reverse('crm:embudo'), fetch_redirect_response=False)

    def test_clave_mal_se_muestra_como_error(self):
        ConfigCRM.objects.update(correo_clave='mala')
        self.leer()
        cfg = ConfigCRM.actual()
        self.assertTrue(cfg.correo_error)
        self.assertIn('No se pudo leer el buzón', cfg.correo_resultado)

    def test_no_lee_dos_veces_a_la_vez(self):
        ConfigCRM.objects.update(correo_leyendo=timezone.now())
        r = leer_buzon(ConfigCRM.actual())
        self.assertTrue(r.ocupado)
        self.assertEqual(ImapFalso.leidos, [])
        ConfigCRM.objects.update(correo_leyendo=timezone.now() - timedelta(minutes=10))  # quedó colgada
        r = leer_buzon(ConfigCRM.actual())
        self.assertEqual(r.total, 2)
