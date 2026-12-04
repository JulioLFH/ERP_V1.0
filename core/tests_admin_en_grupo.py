"""v1.117.59: en Empresas del grupo › Usuarios corporativos, los administradores de la principal también tienen
«Editar» (antes solo la insignia): abre su ficha en Ajustes › Usuarios de la principal."""
from django.contrib.auth.models import User
from django.urls import reverse

from .tests_grupo import CLAVE, Base


class EditarAdministradorDesdeElGrupoTest(Base):
    def setUp(self):
        super().setUp()
        self.jefe = User.objects.create_superuser('jefe', 'jefe@holding.pe', CLAVE)
        self.otra = User.objects.create_superuser('madeleyne', 'm@holding.pe', CLAVE, first_name='Madeleyne')
        self.ingresar('jefe')

    def test_la_fila_del_administrador_tiene_editar(self):
        r = self.client.get(reverse('grupo_empresas'))
        self.assertContains(r, reverse('grupo_corporativo', args=[self.otra.pk]))
        self.assertContains(r, reverse('grupo_corporativo', args=[self.jefe.pk]))

    def test_abre_su_ficha_y_se_guarda(self):
        r = self.client.get(reverse('grupo_corporativo', args=[self.otra.pk]))
        self.assertRedirects(r, reverse('usuario_editar', args=[self.otra.pk]))
        r = self.client.post(reverse('usuario_editar', args=[self.otra.pk]), {
            'username': 'madeleyne', 'first_name': 'Madeleyne', 'last_name': 'Condor', 'email': 'm@holding.pe',
            'is_active': 'on', 'es_admin': 'on'})
        self.assertRedirects(r, reverse('usuarios'))
        self.otra.refresh_from_db()
        self.assertEqual(self.otra.last_name, 'Condor')
        self.assertTrue(self.otra.is_superuser)

    def test_desde_otra_empresa_pasa_a_la_principal(self):
        self.client.post(reverse('cambiar_empresa'), {'empresa': 'empresa2'})
        self.assertEqual(self.client.session['empresa'], 'empresa2')
        r = self.client.get(reverse('grupo_corporativo', args=[self.otra.pk]))
        self.assertRedirects(r, reverse('usuario_editar', args=[self.otra.pk]), fetch_redirect_response=False)
        self.assertEqual(self.client.session['empresa'], 'default')
        self.assertContains(self.client.get(r['Location']), 'value="madeleyne"')

    def test_un_no_administrador_no_entra(self):
        User.objects.create_user('ana', 'a@holding.pe', CLAVE)
        from .models import UsuarioCorporativo
        UsuarioCorporativo.objects.create(usuario=User.objects.get(username='ana'), todas=True, empresas=[])
        self.client.logout()
        self.ingresar('ana')
        r = self.client.get(reverse('grupo_corporativo', args=[self.otra.pk]))
        self.assertEqual(r.status_code, 403)
