"""v1.117.58: «Nuevo cliente» desde un documento se abre sobrepuesto en la misma página (un marco del propio ERP)."""
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse


class AltaSobrepuestaTest(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser('alta58', 'a@a.com', 'x'))

    def test_la_ficha_en_ventana_se_puede_mostrar_dentro_del_mismo_sitio(self):
        r = self.client.get(reverse('tercero_nuevo') + '?popup=1&tipo=CLIENTE&campo=id_tercero')
        self.assertEqual(r['X-Frame-Options'], 'SAMEORIGIN')
        self.assertIn("frame-ancestors 'self'", r['Content-Security-Policy'])
        self.assertNotIn('{nonce}', r['Content-Security-Policy'])
        self.assertIn(f"'nonce-{r.wsgi_request.csp_nonce}'", r['Content-Security-Policy'])

    def test_el_resto_del_sistema_sigue_sin_poder_mostrarse_en_un_marco(self):
        for url in (reverse('tercero_nuevo'), reverse('terceros'), reverse('home')):
            r = self.client.get(url)
            self.assertEqual(r['X-Frame-Options'], 'DENY', url)
            self.assertIn("frame-ancestors 'none'", r['Content-Security-Policy'], url)

    def test_al_guardar_avisa_al_documento_y_cierra_el_recuadro(self):
        r = self.client.post(reverse('tercero_nuevo') + '?popup=1&tipo=CLIENTE&campo=id_tercero',
                             {'tipo': 'CLIENTE', 'tipo_doc': '6', 'numero_doc': '20617171717', 'nombre': 'CLI MARCO SAC',
                              'dias_credito': '0', 'activo': 'on'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['X-Frame-Options'], 'SAMEORIGIN')
        self.assertContains(r, 'marco.postMessage(datos, window.location.origin)')
        self.assertContains(r, "ceiba:cerrar-alta")
