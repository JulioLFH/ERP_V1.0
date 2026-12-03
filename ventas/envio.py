"""Envío del comprobante al cliente por correo (con PDF y XML) o por WhatsApp."""
import re
import urllib.request
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect

from core import correo
from core.auditoria import registrar

from .models import Venta

EMAIL = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


def _descargar(url, nombre, tipo):
    """Archivo del comprobante electrónico (PDF/XML/CDR del OSE); None si no está disponible."""
    if not url:
        return None
    try:
        with urllib.request.urlopen(url, timeout=15) as r:  # noqa: S310 - enlaces del OSE configurado
            return nombre, r.read(), tipo
    except Exception:
        return None


def _guardado(url):
    """v1.117.55: XML y CDR de la facturación directa con SUNAT: están guardados en el ERP (el enlace es a su sustento,
    que pide sesión), así que se leen de la base en lugar de descargarlos. None si el enlace no es de un sustento."""
    from django.urls import Resolver404, resolve

    from core.models import Sustento
    try:
        ruta = resolve(url.split('?', 1)[0])
    except Resolver404:
        return None
    if ruta.url_name != 'sustento_ver':
        return None
    s = Sustento.objects.select_related('archivo').filter(pk=ruta.kwargs.get('pk')).first()
    return (s.archivo.contenido or None) if s else None


def _archivo(url, nombre, tipo, nombre_guardado=None, tipo_guardado=None):
    if not url:
        return None
    if url.startswith('/'):  # guardado en el ERP (facturación directa)
        datos = _guardado(url)
        return (nombre_guardado or nombre, datos, tipo_guardado or tipo) if datos else None
    return _descargar(url, nombre, tipo)


NAVEGADORES = [r'C:\Program Files\Google\Chrome\Application\chrome.exe',
               r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
               r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
               r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
               '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser']


def pdf_impreso(request, venta):
    """v1.117.55: PDF de la representación impresa del ERP (la misma de «Imprimir»), con Chrome o Edge sin ventana.
    Se usa cuando el OSE no da el PDF (facturación directa con SUNAT). None si no hay navegador o falla."""
    import os
    import subprocess
    import tempfile
    from pathlib import Path

    from .views import ventas_views
    navegador = next((n for n in NAVEGADORES if os.path.exists(n)), None)
    if not navegador:
        return None
    try:
        html = ventas_views.imprimir(request, venta.pk).content
        with tempfile.TemporaryDirectory(prefix='ceiba-pdf-') as tmp:
            pagina, pdf = Path(tmp) / 'comprobante.html', Path(tmp) / 'comprobante.pdf'
            pagina.write_bytes(html)
            subprocess.run([navegador, '--headless=new', '--disable-gpu', '--no-first-run', '--no-pdf-header-footer',
                            '--virtual-time-budget=8000', f'--user-data-dir={Path(tmp) / "perfil"}',
                            f'--print-to-pdf={pdf}', pagina.as_uri()],
                           capture_output=True, timeout=90, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            datos = pdf.read_bytes() if pdf.exists() else b''
            return datos if datos.startswith(b'%PDF') else None
    except Exception:  # sin PDF el correo sale igual, con el XML y el CDR
        import logging
        logging.getLogger(__name__).exception('No se pudo generar el PDF de %s', venta)
        return None


def adjuntos(venta, request=None):
    from core.models import Empresa
    base = f'{Empresa.actual().ruc}-{venta.tipo_comprobante}-{venta.numero_completo}'  # nombre según SUNAT
    pdf = _archivo(venta.enlace_pdf, f'{base}.pdf', 'application/pdf')
    if not pdf and request is not None:  # el OSE no lo da: la representación impresa del ERP
        datos = pdf_impreso(request, venta)
        pdf = (f'{base}.pdf', datos, 'application/pdf') if datos else None
    archivos = [pdf,
                _archivo(venta.enlace_xml, f'{base}.xml', 'application/xml'),
                _archivo(venta.enlace_cdr, f'R-{base}.zip', 'application/zip', f'R-{base}.xml', 'application/xml')]
    return [a for a in archivos if a]


@login_required
def enviar_correo(request, pk):
    venta = get_object_or_404(Venta.objects.select_related('tercero'), pk=pk)
    if request.method != 'POST':
        return redirect('ventas:detalle', pk)
    destinos = [d.strip() for d in re.split(r'[,;\s]+', request.POST.get('para', '')) if d.strip()]
    invalidos = [d for d in destinos if not EMAIL.match(d)]
    if not destinos or invalidos:
        messages.error(request, 'Indique uno o más correos válidos' + (f': {", ".join(invalidos)}' if invalidos else '.'))
        return redirect('ventas:detalle', pk)
    if venta.estado == 'ANULADO':
        messages.error(request, 'El comprobante está anulado.')
        return redirect('ventas:detalle', pk)
    archivos = adjuntos(venta, request)
    try:
        correo.enviar(destinos, f'{venta.get_tipo_comprobante_display()} {venta.numero_completo}',
                      'ventas/correo_comprobante.html',
                      {'v': venta, 'mensaje': request.POST.get('mensaje', '').strip()[:1000],
                       'adjuntos': [a[0] for a in archivos]}, adjuntos=archivos)
    except correo.ErrorCorreo as exc:
        messages.error(request, str(exc))
        return redirect('ventas:detalle', pk)
    registrar('ENVIAR', venta, {'Correo': ', '.join(destinos), 'Adjuntos': ', '.join(a[0] for a in archivos)})
    messages.success(request, f'Comprobante enviado a {", ".join(destinos)}' +
                     (f' con {", ".join(a[0] for a in archivos)}.' if archivos else
                      '. No se adjuntó PDF/XML: el comprobante aún no tiene archivos del OSE.'))
    return redirect('ventas:detalle', pk)


@login_required
def whatsapp(request, pk):
    """Abre WhatsApp con el mensaje y el enlace al PDF; queda registrado en la auditoría."""
    venta = get_object_or_404(Venta.objects.select_related('tercero'), pk=pk)
    telefono = re.sub(r'\D', '', request.GET.get('telefono') or venta.tercero.telefono or '')
    if len(telefono) == 9:  # celular peruano sin código de país
        telefono = f'51{telefono}'
    texto = (f'Hola {venta.tercero.nombre}, le enviamos su {venta.get_tipo_comprobante_display().lower()} '
             f'{venta.numero_completo} por {"US$" if venta.moneda == "USD" else "S/"} {venta.total:,.2f}.')
    if venta.enlace_pdf:
        texto += f' PDF: {venta.enlace_pdf}'
    registrar('ENVIAR', venta, {'WhatsApp': telefono or '(sin número)'})
    return redirect(f'https://wa.me/{telefono}?text={quote(texto)}')
