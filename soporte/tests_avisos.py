"""v1.117.64: cuando soporte responde un ticket, su autor ve el aviso (campana, menú y lista) hasta que lo abre."""
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from core.models import TicketVisto

from .models import Comentario, Ticket
from .tests import Base


class AvisoRespuestaSoporteTest(Base):
    def setUp(self):
        super().setUp()
        self.ingresar('vendedor')
        self.crear()
        self.t = Ticket.objects.using('tickets').get()

    def responder(self, texto='Ya lo revisamos: vuelva a intentar.', ticket=None):
        """Lo que hace el Helpdesk al responder: un comentario de soporte en la base central."""
        return Comentario.objects.using('tickets').create(ticket=ticket or self.t, autor='agente', de_soporte=True,
                                                          autor_nombre='Soporte Ceiba', texto=texto)

    def campana(self):
        return self.client.get(reverse('alertas_json')).json()

    def test_sin_respuesta_no_hay_aviso(self):
        d = self.campana()
        self.assertEqual(d['soporte'], 0)
        self.assertNotIn('Soporte respondió', str(d['alertas']))

    def test_respuesta_de_soporte_avisa_y_al_abrir_queda_leida(self):
        self.responder()
        d = self.campana()
        self.assertEqual(d['soporte'], 1)
        aviso = next(a for a in d['alertas'] if a.get('clave') == 'soporte')
        self.assertEqual(aviso['titulo'], 'Soporte respondió su ticket')
        self.assertIn(self.t.codigo, aviso['detalle'])
        self.assertEqual(aviso['url'], reverse('soporte:detalle', args=[self.t.pk]))
        lista = self.client.get(reverse('soporte:lista'))
        self.assertContains(lista, 'Respuesta nueva')
        self.assertContains(lista, 'Soporte respondió 1 de sus tickets')
        r = self.client.get(reverse('soporte:detalle', args=[self.t.pk]))
        self.assertContains(r, '<span class="badge text-bg-warning">Nueva</span>', html=False)
        self.assertTrue(TicketVisto.objects.filter(usuario='vendedor', ticket_id=self.t.pk).exists())
        # leído: la campana se recalcula al momento (sin esperar la caché)
        self.assertEqual(self.campana()['soporte'], 0)
        self.assertNotContains(self.client.get(reverse('soporte:lista')), 'Respuesta nueva')
        self.assertNotContains(self.client.get(reverse('soporte:detalle', args=[self.t.pk])), '>Nueva</span>')

    def test_otra_respuesta_despues_de_leer_vuelve_a_avisar(self):
        self.responder()
        self.client.get(reverse('soporte:detalle', args=[self.t.pk]))
        TicketVisto.objects.update(visto=timezone.now() - timedelta(minutes=5))
        self.responder('¿Nos envía una captura?')
        self.assertEqual(self.campana()['soporte'], 1)

    def test_varios_tickets_llevan_a_la_lista_filtrada(self):
        self.crear(titulo='Otro problema con el kardex', descripcion='El kardex no cuadra con el inventario.')
        otro = Ticket.objects.using('tickets').exclude(pk=self.t.pk).get()
        self.responder()
        self.responder(ticket=otro)
        d = self.campana()
        self.assertEqual(d['soporte'], 2)
        aviso = next(a for a in d['alertas'] if a.get('clave') == 'soporte')
        self.assertEqual(aviso['url'], reverse('soporte:lista') + '?estado=nuevas')
        r = self.client.get(reverse('soporte:lista') + '?estado=nuevas')
        self.assertEqual({t.pk for t in r.context['page_obj']}, {self.t.pk, otro.pk})

    def test_si_el_usuario_ya_contesto_despues_no_es_nueva(self):
        """Respuestas de antes del aviso: si el usuario escribió después, ya la vio (no hay TicketVisto)."""
        c = self.responder()
        Comentario.objects.using('tickets').filter(pk=c.pk).update(creado=timezone.now() - timedelta(hours=1))
        Comentario.objects.using('tickets').create(ticket=self.t, autor='vendedor', texto='Gracias, ya funciona.')
        self.assertEqual(self.campana()['soporte'], 0)

    def test_solo_avisa_al_autor_del_ticket(self):
        self.responder()
        self.ingresar('gerente')  # el administrador ve el ticket, pero no es suyo
        self.assertEqual(self.campana()['soporte'], 0)
        r = self.client.get(reverse('soporte:detalle', args=[self.t.pk]))
        self.assertNotContains(r, '>Nueva</span>')
        self.ingresar('vendedor')  # que el administrador lo abra no lo marca leído para el autor
        self.assertEqual(self.campana()['soporte'], 1)

    def test_respuesta_antigua_no_avisa(self):
        c = self.responder()
        Comentario.objects.using('tickets').filter(pk=c.pk).update(creado=timezone.now() - timedelta(days=61))
        self.assertEqual(self.campana()['soporte'], 0)

    def test_mensaje_propio_no_avisa(self):
        self.client.post(reverse('soporte:detalle', args=[self.t.pk]), {'accion': 'comentar', 'texto': 'Más datos.'})
        self.assertEqual(self.campana()['soporte'], 0)
