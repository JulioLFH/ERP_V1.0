"""v1.117.18: estado del buzón comercial (última revisión, próxima y «Revisar ahora») en el CRM y en las
solicitudes de recojo."""
from django import template

register = template.Library()


@register.inclusion_tag('ventas/_buzon_estado.html', takes_context=True)
def buzon_estado(context):
    from ventas.models import ConfigCRM
    cfg = ConfigCRM.actual()
    request = context.get('request')
    return {'cfg': cfg, 'listo': cfg.buzon_listo, 'proxima': cfg.correo_proxima,
            'volver': request.get_full_path() if request else '', 'csrf_token': context.get('csrf_token')}
