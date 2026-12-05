"""v1.117.64: aviso al usuario cuando soporte responde su ticket.

Una respuesta de soporte (Comentario.de_soporte, la escribe el Helpdesk en la base central) es «nueva» para el autor del
ticket si llegó después de lo último que él hizo en el ticket: abrirlo en el ERP (core.TicketVisto, en la base de la
empresa, no en la central compartida) o escribir en él. Así, al estrenar el aviso no salen como nuevas las respuestas
que el usuario ya contestó.

El aviso sale en la campana (core/alertas.py), con un contador en el menú del usuario › Soporte y tickets, y en la lista
de tickets; al abrir el ticket queda leído.
"""
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Max, Q
from django.utils import timezone

from .models import Ticket

DIAS = 60  # respuestas más antiguas ya no avisan


def _corte(ticket, visto, ultima_propia):
    # el reloj de Windows avanza de a ~15 ms: una respuesta puede quedar con la misma hora que el ticket
    return max(x for x in (ticket.creado - timedelta(seconds=1), visto, ultima_propia) if x is not None)


def sin_leer(user):
    """Tickets del usuario (en la empresa activa) con respuestas de soporte que aún no vio, de la más reciente a la más
    antigua. Cada ticket trae `ultima_soporte`."""
    from core.models import TicketVisto
    from erp import empresas as reg

    from .views import instalacion
    usuario = user.get_username()
    tickets = list(
        Ticket.objects.filter(instalacion=instalacion(), empresa_alias=reg.actual(), usuario=usuario)
        .annotate(ultima_soporte=Max('comentarios__creado', filter=Q(comentarios__de_soporte=True)),
                  ultima_propia=Max('comentarios__creado',
                                    filter=Q(comentarios__de_soporte=False, comentarios__autor=usuario)))
        .filter(ultima_soporte__gte=timezone.now() - timedelta(days=DIAS))
        .only('id', 'titulo', 'estado', 'creado').order_by())
    if not tickets:
        return []
    vistos = dict(TicketVisto.objects.filter(usuario=usuario, ticket_id__in=[t.pk for t in tickets])
                  .values_list('ticket_id', 'visto'))
    nuevos = [t for t in tickets if t.ultima_soporte > _corte(t, vistos.get(t.pk), t.ultima_propia)]
    return sorted(nuevos, key=lambda t: t.ultima_soporte, reverse=True)


def corte_de(user, ticket, comentarios):
    """Desde cuándo una respuesta de soporte es nueva para este usuario en este ticket (None si no es su ticket)."""
    from core.models import TicketVisto
    usuario = user.get_username()
    if ticket.usuario != usuario:
        return None
    visto = TicketVisto.objects.filter(usuario=usuario, ticket_id=ticket.pk).values_list('visto', flat=True).first()
    propia = max((c.creado for c in comentarios if not c.de_soporte and c.autor == usuario), default=None)
    return _corte(ticket, visto, propia)


def marcar_visto(user, ticket):
    from core.models import TicketVisto
    TicketVisto.objects.update_or_create(usuario=user.get_username(), ticket_id=ticket.pk,
                                         defaults={'visto': timezone.now()})
    cache.delete(f'alertas:{user.pk}')  # la campana se recalcula sin esperar los minutos de caché
