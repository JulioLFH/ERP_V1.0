"""Pantallas de escritorio del operador logístico: solicitudes, guías de los clientes, tablero por destino,
consolidados, bitácora, costo por guía y configuración (clientes autorizados, maestro de estados)."""
from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from core.models import Tercero
from core.permisos import puede

from . import lector_qr
from . import servicios as srv
from .cotizacion import cotizacion_de
from .forms import (ClienteLogisticoForm, ConfigForm, EmitirForm, EstadoForm, SolicitudForm, TransportistaForm)
from .xml_guias import ErrorXML
from .models import (BitacoraEstado, ClienteLogistico, ConfigOperador, Consolidado, EstadoLogistico, GuiaCliente,
                     SolicitudRecojo)


def _error(request, exc):
    messages.error(request, str(exc))


@login_required
def tablero(request):
    EstadoLogistico.cargar_base()
    conteo = dict(GuiaCliente.objects.values_list('estado').annotate(n=Count('id')))
    estados = [(e, conteo.get(e.pk, 0)) for e in EstadoLogistico.objects.filter(activo=True)]
    hoy = timezone.localdate()
    return render(request, 'operador_logistico/tablero.html', {
        'estados': estados,
        'solicitudes': SolicitudRecojo.objects.filter(estado='ASIGNADO').select_related('cliente', 'operador')[:20],
        'grupos': Consolidado.objects.filter(estado__in=('ARMANDO', 'CONFIRMADO')).annotate(n=Count('guias'))[:20],
        'en_trayecto': Consolidado.objects.filter(estado__in=('EMITIDO', 'EN_TRAYECTO'))
        .select_related('guia', 'transportista')[:20],
        'entregadas_hoy': GuiaCliente.objects.filter(entregado_en__date=hoy).count(),
        'pendientes_datos': GuiaCliente.objects.filter(datos_completos=False).exclude(estado__codigo='ENTREGADO').count(),
    })


# ---------------------------------------------------------------- solicitudes
def _asignar_varias(request):
    """v1.117.59: asignación masiva: las solicitudes marcadas, al mismo operador y con la misma fecha de recojo."""
    from django.contrib.auth.models import User
    if not puede(request.user, 'operador_logistico.planificar'):
        raise PermissionDenied
    ids = [int(x) for x in request.POST.getlist('sol') if x.isdigit()]
    if not ids:
        messages.error(request, 'Marque las solicitudes que quiere asignar.')
        return
    operador = User.objects.filter(pk=request.POST.get('operador') or 0, is_active=True).first()
    try:
        fecha = date.fromisoformat(request.POST.get('fecha_recojo', ''))
    except ValueError:
        messages.error(request, 'Indique la fecha del recojo.')
        return
    hechas, errores = [], []
    for sol in SolicitudRecojo.objects.filter(pk__in=ids).order_by('pk'):
        try:
            srv.asignar_solicitud(sol, operador, fecha, request.user)
            hechas.append(sol.numero)
        except srv.ErrorOperador as exc:
            errores.append(str(exc))
    if hechas:
        quien = (operador.get_full_name() or operador.username) if operador else 'sin operador fijo'
        messages.success(request, f'{len(hechas)} solicitud(es) asignada(s) a {quien} · recojo el {fecha:%d/%m/%Y}: '
                                  f'{", ".join(hechas)}.')
    for e in errores:
        messages.error(request, e)


@login_required
def solicitudes(request):
    if request.method == 'POST' and request.POST.get('accion') == 'asignar_varias':
        _asignar_varias(request)
        return redirect(request.get_full_path())
    qs = SolicitudRecojo.objects.select_related('cliente', 'operador').annotate(n_guias=Count('guias'))
    estado = request.GET.get('estado', 'ASIGNADO')
    if estado == 'OBSERVADA':  # v1.117.31: el pedido no cumplió el formato
        qs = qs.filter(estado='ASIGNADO').exclude(observaciones='')
    elif estado in dict(SolicitudRecojo.ESTADOS):
        qs = qs.filter(estado=estado)
    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(Q(numero__icontains=q) | Q(cliente__nombre__icontains=q) | Q(remitente__icontains=q))
    return render(request, 'operador_logistico/solicitudes.html', {
        'page_obj': Paginator(qs.order_by('-creado', '-id'), 50).get_page(request.GET.get('page')), 'estado': estado, 'q': q,
        'estados': [('OBSERVADA', 'Observadas (no cumplen el formato)'), *SolicitudRecojo.ESTADOS],
        'observadas': SolicitudRecojo.objects.filter(estado='ASIGNADO').exclude(observaciones='').count(),
        # v1.117.59: asignación masiva
        'masiva': puede(request.user, 'operador_logistico.planificar') and estado in ('ASIGNADO', 'OBSERVADA'),
        'operadores': _operadores_recojo(), 'hoy': timezone.localdate()})


def _operadores_recojo():
    """Los operadores de recojo registrados (o, si no hay, todos los usuarios activos)."""
    from django.contrib.auth.models import User

    from .models import OperadorRecojo
    ids = OperadorRecojo.objects.values_list('usuario_id', flat=True)
    qs = User.objects.filter(is_active=True)
    return (qs.filter(pk__in=ids) if ids.exists() else qs).order_by('first_name', 'username')


@login_required
def formato_pedido(request):
    """v1.117.31: el formato del pedido de recojo que deben seguir los clientes (texto o plantilla Excel)."""
    from .pedido import TEXTO_FORMATO
    return render(request, 'operador_logistico/formato_pedido.html', {'texto': TEXTO_FORMATO})


@login_required
def plantilla_pedido(request):
    from django.http import HttpResponse

    from .pedido import plantilla_excel
    r = HttpResponse(plantilla_excel(),
                     content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    r['Content-Disposition'] = 'attachment; filename="pedido_de_recojo.xlsx"'
    return r


@login_required
def solicitud_nueva(request):
    form = SolicitudForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        d = form.cleaned_data
        sol = srv.crear_solicitud(d['cliente'], 'MANUAL', '', '', d.get('mensaje') or '', request.user, unir=False,
                                  operador=d.get('operador'), almacen=d.get('almacen'), bultos=d.get('bultos'),
                                  contacto=d.get('contacto'), fecha=d.get('fecha_recojo'))
        messages.success(request, f'Solicitud {sol.numero} registrada.')
        return redirect('operador_logistico:solicitud', sol.pk)
    return render(request, 'operador_logistico/solicitud_nueva.html', {'form': form})


@login_required
def solicitud(request, pk):
    sol = get_object_or_404(SolicitudRecojo.objects.select_related('cliente', 'operador', 'atendida_por'), pk=pk)
    if request.method == 'POST':
        accion = request.POST.get('accion')
        try:
            if accion == 'asignar':  # v1.117.35: con la fecha del recojo
                from django.contrib.auth.models import User
                operador = User.objects.filter(pk=request.POST.get('operador') or 0, is_active=True).first()
                try:
                    fecha = date.fromisoformat(request.POST.get('fecha_recojo', ''))
                except ValueError:
                    raise srv.ErrorOperador('Indique la fecha del recojo.')
                sol = srv.asignar_solicitud(sol, operador, fecha, request.user)
                messages.success(request, (f'Asignada a {operador.get_full_name() or operador.username}' if operador
                                           else 'Sin operador fijo') + f' · recojo el {fecha:%d/%m/%Y}.')
            elif accion in ('xml', 'adjunto'):  # v1.117.31: el XML o el PDF de la guía
                archivo = request.FILES.get('xml') or request.FILES.get('archivo')
                if archivo is None:
                    raise srv.ErrorOperador('Adjunte el XML o el PDF de la guía.')
                if archivo.size > 5 * 1024 * 1024:
                    raise srv.ErrorOperador('El archivo supera los 5 MB.')
                from .entrada import cargar_adjunto
                guia = cargar_adjunto(sol, archivo.name, archivo.read(), request.user)
                messages.success(request, f'Guía {guia.numero_completo} cargada'
                                          + ('' if guia.qr_texto else ' (sin QR: en el recojo se elige de la lista)')
                                          + ('' if guia.datos_completos else ' · faltan sus datos') + '.')
            elif accion == 'levantar':  # v1.117.31: logística revisó el pedido observado
                if not puede(request.user, 'operador_logistico.planificar'):
                    raise PermissionDenied
                from .entrada import levantar_observacion
                levantar_observacion(sol, request.user, request.POST.get('detalle', '').strip()[:200])
                messages.success(request, f'Solicitud {sol.numero} sin observaciones: ya puede ir a una ruta.')
            elif accion == 'quitar_guia':  # v1.117.32: guía escaneada por error
                if not puede(request.user, 'operador_logistico.planificar'):
                    raise PermissionDenied
                guia = sol.guias.filter(pk=request.POST.get('guia') or 0).first()
                if guia is None:
                    raise srv.ErrorOperador('Esa guía ya no está en la solicitud.')
                _, numero = srv.quitar_guia(guia, request.user)
                messages.success(request, f'Guía {numero} quitada de la solicitud {sol.numero}.')
            elif accion == 'guia_manual':  # v1.117.33: guía que no se puede escanear, con los datos de la impresa
                if not puede(request.user, 'operador_logistico.planificar'):
                    raise PermissionDenied
                P = request.POST
                entrega = P.get('entrega', '')
                if entrega.isdigit() and int(entrega) < len(sol.entregas or []):
                    e = sol.entregas[int(entrega)]
                    ubigeo, direccion = e.get('ubigeo', ''), e.get('direccion', '')
                else:
                    ubigeo, direccion = P.get('llegada_ubigeo', ''), P.get('llegada_direccion', '')
                guia, creada = srv.registrar_guia_manual(
                    request.user, sol, P.get('serie', ''), P.get('numero', ''), P.get('bultos'), P.get('peso'),
                    None, P.get('emisor_ruc', ''), ubigeo, direccion, P.get('destinatario_doc', ''),
                    P.get('destinatario_nombre', ''), P.get('fecha_emision', ''))
                messages.success(request, f'Guía {guia.numero_completo} {"registrada" if creada else "completada"} '
                                          f'a mano · {guia.destino}' + (' · recogida' if guia.recogida_en else
                                                                       ' · por recoger') + '.')
            elif accion == 'amarrar':  # v1.117.45: la guía del cliente para la carga recogida sin guía
                if not puede(request.user, 'operador_logistico.planificar'):
                    raise PermissionDenied
                carga = sol.guias.filter(pk=request.POST.get('guia') or 0, tipo=srv.SIN_GUIA).first()
                if carga is None:
                    raise srv.ErrorOperador('Esa carga ya no está pendiente de su guía.')
                anterior = carga.numero_completo
                guia = srv.amarrar_guia(carga, request.user, request.POST.get('serie', ''),
                                        request.POST.get('numero', ''), request.POST.get('emisor_ruc', ''))
                messages.success(request, f'Guía {guia.numero_completo} amarrada a la carga {anterior}'
                                          f' · {guia.destino}.')
            elif accion == 'transportista':  # v1.117.31: guía transportista (31) del recojo
                if not _puede_terminar(request.user):  # v1.117.59: el operador o administración
                    raise PermissionDenied
                from logistica.models import Conductor, Vehiculo
                vehiculo = Vehiculo.objects.filter(pk=request.POST.get('vehiculo') or 0, activo=True).first()
                conductor = Conductor.objects.filter(pk=request.POST.get('conductor') or 0, activo=True).first()
                # v1.117.59: cada guía con su punto de llegada (editable); se emiten las confirmadas
                for g in srv.por_emitir_transportista(sol):
                    if str(g.pk) not in request.POST.getlist('guia'):
                        continue
                    srv.poner_llegada_grt(g, request.POST.get(f'ubigeo_{g.pk}', ''),
                                          request.POST.get(f'direccion_{g.pk}', ''), request.user,
                                          request.POST.get(f'ok_{g.pk}') == '1')
                emitidas = srv.emitir_transportista_recojo(sol, request.user, vehiculo, conductor)
                messages.success(request, 'Guía(s) transportista emitida(s): ' +
                                 ', '.join(f'{g.serie}-{g.numero}' for g in emitidas) + '.')
            elif accion == 'anular':
                if sol.estado != 'ASIGNADO':
                    raise srv.ErrorOperador('Solo se anula una solicitud que aún no se atendió.')
                srv._estado_solicitud(sol, 'ANULADA', request.user, 'PANTALLA',
                                      request.POST.get('motivo', '').strip()[:200] or 'Anulada')
                sol.save(update_fields=['estado'])
                messages.success(request, f'Solicitud {sol.numero} anulada.')
            elif accion == 'terminar':  # v1.117.20: cerrar el recojo aunque falte escanear alguna guía
                if not _puede_terminar(request.user):
                    raise PermissionDenied
                _, faltan = srv.terminar_recojo(request.user, sol)
                messages.success(request, f'Recojo de {sol.numero} terminado.' + (
                    f' Sin escanear: {", ".join(g.numero_completo for g in faltan)}.' if faltan else ''))
        except (srv.ErrorOperador, ErrorXML) as exc:
            _error(request, exc)
        return redirect('operador_logistico:solicitud', pk)
    from django.contrib.auth.models import User

    from logistica.models import Conductor, Vehiculo
    por_emitir = srv.por_emitir_transportista(sol)
    for g in por_emitir:  # v1.117.59: su punto de llegada, para confirmarlo o editarlo
        g.llegada_u, g.llegada_d = g.llegada_grt
        g.llegada_lugar = srv.lugar_ubigeo(g.llegada_u)
    vehiculo_ruta, conductor_ruta = srv.transporte_del_recojo(sol) if por_emitir else (None, None)
    guias = list(sol.guias.select_related('estado', 'consolidado', 'operador_destino', 'guia_transportista'))
    for g in guias:  # v1.117.32: la escaneada por error se puede quitar
        g.quitable = srv.puede_quitarse(g)
    por_amarrar = [g for g in guias if g.sin_guia]  # v1.117.45: recogidas sin guía del cliente
    sueltas = [g for g in guias if not g.sin_guia and not g.recogida_en] if por_amarrar else []
    return render(request, 'operador_logistico/solicitud.html', {
        'sol': sol, 'guias': guias, 'por_amarrar': por_amarrar, 'sueltas': sueltas,
        'fecha_sugerida': sol.fecha_recojo or timezone.localdate(sol.creado),  # v1.117.35: o el día del correo
        'agencia': srv.guias_agencia_de_solicitud(sol),
        'por_emitir': por_emitir, 'vehiculos': Vehiculo.objects.filter(activo=True) if por_emitir else [],
        'conductores': Conductor.objects.filter(activo=True) if por_emitir else [],
        'vehiculo_ruta': vehiculo_ruta, 'conductor_ruta': conductor_ruta,  # v1.117.41: los de la ruta
        'transportistas': sorted({g.guia_transportista for g in sol.guias.select_related('guia_transportista')
                                  if g.guia_transportista_id}, key=lambda x: x.pk),
        'bitacora': sol.bitacora.select_related('usuario'),
        'operadores': User.objects.filter(is_active=True).order_by('username'),
        'planificar': puede(request.user, 'operador_logistico.planificar'), **_recojo_en_curso(request.user, sol),
        'emite_grt': _puede_terminar(request.user),  # v1.117.59: el operador o administración
        'cotizacion': cotizacion_de(sol)})


def _puede_terminar(usuario):
    return puede(usuario, 'operador_logistico.operar') or puede(usuario, 'operador_logistico.planificar')


def _recojo_en_curso(usuario, sol):
    """v1.117.20: cuántas guías se recogieron y cuáles faltan; el botón «Terminar recojo» si ya empezó."""
    if sol.estado != 'ASIGNADO' or not sol.guias.exists():
        return {'progreso': '', 'faltan': [], 'terminar': False}
    faltan = srv.faltan_recoger(sol)
    empezado = sol.guias.exclude(estado__codigo='ATENDIDO').exists()
    return {'progreso': srv.progreso_recojo(sol) if empezado else '', 'faltan': faltan,
            'terminar': empezado and bool(faltan) and _puede_terminar(usuario)}


# ---------------------------------------------------------------- guías de los clientes
@login_required
def guias(request):
    qs = GuiaCliente.objects.select_related('estado', 'cliente', 'consolidado', 'ultimo_tramo')
    estado = request.GET.get('estado', '')
    if estado:
        qs = qs.filter(estado__codigo=estado)
    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(Q(numero__icontains=q) | Q(serie__icontains=q) | Q(cliente__nombre__icontains=q) |
                       Q(destinatario_nombre__icontains=q) | Q(emisor_ruc__icontains=q) |
                       Q(departamento__icontains=q) | Q(provincia__icontains=q))
    if request.GET.get('pendientes'):
        qs = qs.filter(datos_completos=False)
    return render(request, 'operador_logistico/guias.html', {
        'page_obj': Paginator(qs.order_by('-creado', '-id'), 50).get_page(request.GET.get('page')), 'estado': estado, 'q': q,
        'estados': EstadoLogistico.objects.all()})


@login_required
def guia(request, pk):
    g = get_object_or_404(GuiaCliente.objects.select_related('estado', 'cliente', 'solicitud', 'consolidado__guia',
                                                             'ultimo_tramo'), pk=pk)
    if request.method == 'POST':
        accion = request.POST.get('accion')
        try:
            if accion == 'estado':  # cambio manual (ej. «Actualizar»): queda en la bitácora
                nuevo = get_object_or_404(EstadoLogistico, pk=request.POST.get('estado') or 0, activo=True)
                srv.cambiar_estado(g, nuevo.codigo, request.user, 'PANTALLA',
                                   request.POST.get('detalle', '').strip()[:200] or 'Cambio manual')
                messages.success(request, f'Estado: {nuevo.nombre}.')
            elif accion == 'xml':
                archivo = request.FILES.get('xml')
                if archivo is None:
                    raise srv.ErrorOperador('Adjunte el XML de la guía.')
                nueva, _ = srv.registrar_guia_xml(archivo.read(), g.cliente, g.solicitud, request.user)
                if nueva.pk != g.pk:
                    raise srv.ErrorOperador(f'El XML es de otra guía ({nueva.numero_completo}): se cargó aparte.')
                messages.success(request, 'Datos de la guía completados con su XML.')
            elif accion == 'mover':
                grupo = Consolidado.objects.filter(pk=request.POST.get('grupo') or 0).first()
                srv.mover_guia(g, grupo, request.user)
                messages.success(request, 'Guía movida.')
            elif accion == 'datos':  # v1.117.25: guía escaneada sin XML, datos de la guía impresa
                P = request.POST
                srv.completar_manual(g, request.user, P.get('destinatario_doc', ''), P.get('destinatario_nombre', ''),
                                     P.get('llegada_ubigeo', ''), P.get('llegada_direccion', ''), P.get('bultos'),
                                     P.get('peso'))
                messages.success(request, f'Datos de la guía completados: va a {g.destino} '
                                          f'({g.consolidado.numero if g.consolidado_id else "sin grupo"}).')
            elif accion == 'sunat':  # v1.117.30: SUNAT no respondió a tiempo al escanear
                if not srv.completar_desde_sunat(g, request.user):
                    raise srv.ErrorOperador('SUNAT no respondió o no devolvió la guía. Intente en unos minutos o '
                                            'cárguela con su XML.')
                g.refresh_from_db()
                messages.success(request, f'Datos leídos de SUNAT: guía {g.numero_completo}'
                                          + (f', va a {g.destino}.' if g.destino else '.'))
        except (srv.ErrorOperador, ErrorXML) as exc:
            _error(request, exc)
        return redirect('operador_logistico:guia', pk)
    return render(request, 'operador_logistico/guia.html', {
        'g': g, 'bitacora': g.bitacora.select_related('usuario', 'estado'),
        'estados': EstadoLogistico.objects.filter(activo=True),
        'planificar': puede(request.user, 'operador_logistico.planificar'),
        'qr_sunat': not g.datos_completos and lector_qr.es_enlace_sunat(g.qr_texto)})


# ---------------------------------------------------------------- planificación
@login_required
def planificacion(request):
    if request.method == 'POST':
        accion = request.POST.get('accion')
        try:
            if accion == 'mover':
                g = get_object_or_404(GuiaCliente, pk=request.POST.get('guia') or 0)
                destino = request.POST.get('grupo', '')
                grupo = None if destino == 'nuevo' else get_object_or_404(Consolidado, pk=destino or 0)
                grupo = srv.mover_guia(g, grupo, request.user)
                messages.success(request, f'Guía {g.numero_completo} movida a {grupo.numero}.')
            elif accion == 'confirmar':
                grupo = srv.confirmar_grupo(get_object_or_404(Consolidado, pk=request.POST.get('grupo') or 0),
                                            request.user)
                messages.success(request, f'Grupo {grupo.numero} confirmado: ya puede emitir su guía consolidada.')
                return redirect('operador_logistico:consolidado', grupo.pk)
            elif accion == 'plan_destino':  # v1.117.24
                _guardar_plan(request)
        except srv.ErrorOperador as exc:
            _error(request, exc)
        return redirect('operador_logistico:planificacion')
    from . import rutas as rr
    grupos, sin_destino = srv.tablero()
    return render(request, 'operador_logistico/planificacion.html', {
        'grupos': grupos, 'sin_destino': sin_destino, 'abiertos': [g for g, _ in grupos],
        'planificar': puede(request.user, 'operador_logistico.planificar'), 'operadores': rr.operadores(),
        'transportistas': _transportistas(), **_sedes()})


def _transportistas():
    return Tercero.objects.filter(activo=True, tipo__in=('PROVEEDOR', 'AMBOS')).order_by('nombre')


def _sedes():
    """v1.117.49: las sedes registradas de las agencias de envío, para planificar la ruta de destino."""
    return {'sedes_embarque': list(srv.sedes(embarque=True)), 'sedes_llegada': list(srv.sedes(llegada=True))}


def _sede_post(valor, **filtro):
    from .models import SedeAgencia
    if not valor:
        return None
    sede = SedeAgencia.objects.filter(pk=valor if valor.isdigit() else 0, activa=True, **filtro)         .select_related('agencia__tercero').first()
    if sede is None:
        raise srv.ErrorOperador('Elija la sede de la lista (Agencias de envío).')
    return sede


def _guardar_plan(request):
    """v1.117.24: ruta de destino de un grupo (desde la ruta de recojo o el tablero por destino)."""
    P = request.POST
    grupo = get_object_or_404(Consolidado, pk=P.get('grupo') or 0)
    valor = P.get('transportista') or ''
    transportista = _transportistas().filter(pk=valor if valor.isdigit() else 0).first() if valor else None
    if valor and transportista is None:
        raise srv.ErrorOperador('Elija la agencia o transportista de la lista (proveedores).')
    from django.utils.dateparse import parse_date
    texto = (P.get('fecha_envio') or '').strip()
    try:
        fecha_envio = parse_date(texto) if texto else None
    except ValueError:
        fecha_envio = None
    if texto and fecha_envio is None:
        raise srv.ErrorOperador('La fecha de envío no es válida.')
    sede_embarque = _sede_post(P.get('sede_embarque') or '', embarque=True)
    sede_llegada = _sede_post(P.get('sede_llegada') or '', llegada=True)
    if transportista is not None and (sede_embarque or sede_llegada) and             transportista.pk not in {s.agencia.tercero_id for s in (sede_embarque, sede_llegada) if s}:
        transportista = None  # con sede registrada, la agencia es la de la sede
    srv.planificar_destino(grupo, request.user, transportista, P.get('embarque_ubigeo', ''),
                           P.get('embarque_direccion', ''), P.get('llegada_ubigeo', ''), P.get('llegada_direccion', ''),
                           _operador_post(request), fecha_envio, sede_embarque, sede_llegada)
    messages.success(request, f'Ruta de destino de {grupo.numero} ({grupo.destino}) guardada.')


def _operador_post(request, campo='operador'):
    from django.contrib.auth.models import User
    from . import rutas as rr
    valor = request.POST.get(campo) or ''
    if not valor:
        return None
    operador = User.objects.filter(pk=valor if valor.isdigit() else 0, is_active=True).first()
    if operador is None or operador not in rr.operadores():
        raise srv.ErrorOperador('Elija un operador con permiso para la app del celular.')
    return operador


@login_required
def consolidados(request):
    qs = Consolidado.objects.select_related('guia', 'transportista').annotate(n=Count('guias'))
    estado = request.GET.get('estado', '')
    if estado in dict(Consolidado.ESTADOS):
        qs = qs.filter(estado=estado)
    else:
        qs = qs.exclude(estado='ANULADO')
    return render(request, 'operador_logistico/consolidados.html', {
        'page_obj': Paginator(qs.order_by('-creado', '-id'), 50).get_page(request.GET.get('page')), 'estado': estado,
        'estados': Consolidado.ESTADOS})


@login_required
def consolidado(request, pk):
    c = get_object_or_404(Consolidado.objects.select_related('guia', 'transportista', 'agencia_destino',
                                                             'hoja_reparto'), pk=pk)
    emitir = EmitirForm(request.POST if request.POST.get('accion') == 'emitir' else None,
                        initial={'fecha': timezone.localdate(), 'transportista': c.transportista_id,
                                 'agencia': c.agencia_destino_id, 'llegada_ubigeo': c.llegada_ubigeo,
                                 'llegada_direccion': c.llegada_direccion})
    transporte = TransportistaForm(request.POST if request.POST.get('accion') == 'transportista' else None,
                                   request.FILES or None,
                                   initial={'transportista': c.transportista_id, 'tipo': c.doc_transportista_tipo or '31',
                                            'numero': c.doc_transportista_numero, 'fecha': c.doc_transportista_fecha,
                                            'peso': c.doc_transportista_peso, 'bultos': c.doc_transportista_bultos})
    if request.method == 'POST':
        accion = request.POST.get('accion')
        try:
            if accion == 'confirmar':
                srv.confirmar_grupo(c, request.user)
                messages.success(request, 'Grupo confirmado.')
            elif accion == 'listas':  # v1.117.59: confirmar para despacho lo ya recogido de este grupo
                if not puede(request.user, 'operador_logistico.planificar'):
                    raise PermissionDenied
                recogidas = [g for g in c.guias.select_related('estado') if g.estado.codigo == 'CONFIRMADO']
                srv.marcar_para_despacho(recogidas, request.user, detalle=f'Confirmada para despacho en {c.numero}')
                messages.success(request, f'{len(recogidas)} guía(s) confirmada(s) para despacho.')
            elif accion == 'emitir':
                if not emitir.is_valid():
                    raise srv.ErrorOperador('Revise los datos de la guía consolidada.')
                d = emitir.cleaned_data
                gr = srv.emitir_consolidada(c, request.user, d['agencia'], d['llegada_ubigeo'], d['llegada_direccion'],
                                            d['transportista'], d['fecha'])
                messages.success(request, f'Guía consolidada {gr.numero_completo} emitida con {c.guias.count()} '
                                          f'guía(s) relacionadas. Queda por entregar en la agencia: el operador de '
                                          f'recojo la entrega y carga la guía de envío desde el celular.')
            elif accion == 'transportista':
                if not transporte.is_valid():
                    raise srv.ErrorOperador('Revise los datos del transportista.')
                d = transporte.cleaned_data
                srv.registrar_transportista(c, request.user, d['transportista'], d['tipo'], d['numero'], d['fecha'],
                                            d['peso'], d['bultos'], d['qr'], d['archivo'])
                messages.success(request, 'Documento del transportista ligado a la guía consolidada.')
            elif accion == 'guia_agencia':  # v1.117.35: solo para seguimiento
                if not puede(request.user, 'operador_logistico.planificar'):
                    raise PermissionDenied
                archivos = request.FILES.getlist('archivo')
                if not archivos:
                    raise srv.ErrorOperador('Adjunte el PDF o la foto de la guía de la agencia.')
                for archivo in archivos:
                    _, sols = srv.adjuntar_guia_agencia(c, archivo, request.user, request.POST.get('numero', ''))
                messages.success(request, f'{len(archivos)} guía(s) de la agencia adjunta(s)' + (
                    f' · amarra {", ".join(s.numero for s in sols)}' if sols else '') + '.')
            elif accion == 'hoja':
                hoja = srv.crear_hoja_reparto(c, request.user)
                messages.success(request, f'Hoja de reparto {hoja.numero} creada con las guías del último tramo.')
                return redirect('distribucion:hoja', hoja.pk)
            return redirect('operador_logistico:consolidado', pk)
        except srv.ErrorOperador as exc:
            _error(request, exc)
            if accion not in ('emitir', 'transportista'):
                return redirect('operador_logistico:consolidado', pk)
    total, costos = srv.costos(c)
    from logistica.models import GuiaRemision
    todas = list(c.guias.select_related('estado'))  # v1.117.59: las confirmadas para despacho viajan
    listas = [g for g in todas if g.despacho_listo_en and g.estado.codigo == 'CONFIRMADO']
    return render(request, 'operador_logistico/consolidado.html', {
        'listas': listas, 'esperan': len(todas) - len(listas),
        'por_confirmar': sum(1 for g in todas if g.estado.codigo == 'CONFIRMADO' and not g.despacho_listo_en),
        'solicitudes': srv.solicitudes_de_despacho(c), 'docs_agencia': srv.guias_agencia(c),  # v1.117.35
        'c': c, 'guias': c.guias.select_related('estado', 'cliente', 'ultimo_tramo'), 'emitir': emitir,
        'transporte': transporte, 'total_costo': total, 'costos': dict((g.pk, v) for g, v in costos),
        'ultimos': GuiaRemision.objects.filter(guias_cliente__consolidado=c).distinct().prefetch_related('relacionados'),
        'planificar': puede(request.user, 'operador_logistico.planificar')})


@login_required
def hoja_despacho(request, pk):
    """Hoja que viaja con el despacho: su QR lo escanea el operador de destino."""
    c = get_object_or_404(Consolidado.objects.select_related('guia', 'transportista'), pk=pk)
    from core.models import Empresa
    return render(request, 'operador_logistico/hoja_despacho.html', {
        'c': c, 'guias': c.guias.select_related('cliente'), 'empresa': Empresa.actual()})


# ---------------------------------------------------------------- reportes
@login_required
def bitacora(request):
    qs = BitacoraEstado.objects.select_related('guia', 'solicitud', 'usuario', 'estado')
    hoy = timezone.localdate()
    try:
        from datetime import date
        desde = date.fromisoformat(request.GET.get('desde', ''))
    except ValueError:
        desde = hoy - timedelta(days=7)
    qs = qs.filter(fecha__date__gte=desde)
    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(Q(guia__numero__icontains=q) | Q(solicitud__numero__icontains=q) | Q(detalle__icontains=q) |
                       Q(usuario__username__icontains=q))
    return render(request, 'operador_logistico/bitacora.html', {
        'page_obj': Paginator(qs.order_by('-fecha', '-id'), 100).get_page(request.GET.get('page')), 'desde': desde,
        'q': q})


@login_required
def recibido_ceibago(request):
    """Lo que Ceiba GO mandó a su cola de sincronización (se guarda tal cual; aún no genera asientos)."""
    from .models import RegistroCeibaGO
    qs = RegistroCeibaGO.objects.select_related('usuario')
    tipo = request.GET.get('tipo', '')
    if tipo:
        qs = qs.filter(tipo=tipo)
    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(pedido__icontains=q)
    return render(request, 'operador_logistico/recibido_ceibago.html', {
        'page_obj': Paginator(qs, 100).get_page(request.GET.get('page')), 'tipo': tipo, 'q': q,
        'tipos': RegistroCeibaGO.TIPOS})


@login_required
def costos(request):
    filas = []
    for c in Consolidado.objects.filter(guia__isnull=False).select_related('guia').order_by('-creado')[:100]:
        total, por_guia = srv.costos(c)
        filas.append((c, total, por_guia))
    return render(request, 'operador_logistico/costos.html', {'filas': filas})


# ---------------------------------------------------------------- configuración
@login_required
def clientes(request):
    qs = Tercero.objects.filter(activo=True, tipo__in=('CLIENTE', 'AMBOS'))
    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(Q(nombre__icontains=q) | Q(numero_doc__icontains=q))
    elif not request.GET.get('todos'):  # por defecto, los que ya tienen ficha logística (con o sin contrato)
        qs = qs.filter(servicio_logistico__isnull=False)
    qs = qs.select_related('servicio_logistico').annotate(n_autorizados=Count('servicio_logistico__autorizados'))
    return render(request, 'operador_logistico/clientes.html', {
        'page_obj': Paginator(qs.order_by('nombre'), 50).get_page(request.GET.get('page')), 'q': q})


@login_required
def cliente(request, pk):
    t = get_object_or_404(Tercero, pk=pk)
    perfil = ClienteLogistico.objects.filter(tercero=t).first() or ClienteLogistico(tercero=t)
    form = ClienteLogisticoForm(request.POST or None, instance=perfil)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'Servicio logístico de {t.nombre} guardado.')
        return redirect('operador_logistico:cliente', pk)
    return render(request, 'operador_logistico/cliente.html', {
        'form': form, 't': t, 'perfil': perfil,
        'configurar': puede(request.user, 'operador_logistico.configurar')})


@login_required
def estados(request):
    EstadoLogistico.cargar_base()
    if request.method == 'POST':
        e = get_object_or_404(EstadoLogistico, pk=request.POST.get('estado') or 0)
        form = EstadoForm(request.POST, instance=e, prefix=f'e{e.pk}')
        if form.is_valid():
            form.save()
            if e.inicial:  # un solo estado inicial
                EstadoLogistico.objects.exclude(pk=e.pk).update(inicial=False)
            messages.success(request, f'Estado «{e.nombre}» guardado.')
        else:
            messages.error(request, 'Revise los datos del estado.')
        return redirect('operador_logistico:estados')
    return render(request, 'operador_logistico/estados.html', {
        'filas': [(e, EstadoForm(instance=e, prefix=f'e{e.pk}')) for e in EstadoLogistico.objects.all()],
        'configurar': puede(request.user, 'operador_logistico.configurar')})


@login_required
def configuracion(request):
    form = ConfigForm(request.POST or None, instance=ConfigOperador.actual())
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Configuración guardada.')
        return redirect('operador_logistico:configuracion')
    return render(request, 'operador_logistico/configuracion.html', {
        'form': form, 'configurar': puede(request.user, 'operador_logistico.configurar')})


# ---------------------------------------------------------------- rutas de recojo (v1.117.15)
def _fecha_get(valor):
    try:
        return date.fromisoformat(valor or '')
    except ValueError:
        return timezone.localdate()


@login_required
def rutas(request):
    """Ruta de recojo del día: sugerencia por zona y cercanía, ajuste a mano, operador, fecha, placa y conductor."""
    from django.contrib.auth.models import User

    from logistica.models import Conductor, Vehiculo
    from . import rutas as rr
    from .models import RutaRecojo
    fecha = _fecha_get(request.POST.get('fecha') or request.GET.get('fecha'))
    if request.method == 'POST':
        P, accion = request.POST, request.POST.get('accion', '')
        ruta = RutaRecojo.objects.filter(pk=P.get('ruta') or 0).first()
        sol = SolicitudRecojo.objects.filter(pk=P.get('solicitud') or 0).first()
        try:
            if accion in ('sugerir', 'rehacer'):
                creadas = rr.sugerir(fecha, request.user, rehacer=accion == 'rehacer')
                messages.success(request, f'{len(creadas)} ruta(s) sugerida(s).' if creadas else
                                 'No hay solicitudes por recoger sin ruta para ese día.')
            elif accion == 'nueva':
                ruta = rr.nueva(fecha, request.user, (P.get('zona') or 'Manual').strip()[:60])
                messages.success(request, f'Ruta {ruta.numero} creada: agréguele paradas.')
            elif accion == 'agregar' and sol is not None:
                destino = RutaRecojo.objects.filter(pk=P.get('destino') or 0).first()
                if destino is None:
                    destino = rr.nueva(fecha, request.user)
                rr.agregar(sol, destino)
            elif accion == 'quitar' and sol is not None:
                rr.quitar(sol)
            elif accion in ('subir', 'bajar') and sol is not None:
                rr.mover(sol, -1 if accion == 'subir' else 1)
            elif accion == 'plan_destino':  # v1.117.24: la ruta de destino se planifica con la de recojo
                _guardar_plan(request)
            elif ruta is None:
                raise rr.ErrorRuta('Elija la ruta.')
            elif accion == 'ordenar':
                rr.ordenar_por_cercania(ruta)
                messages.success(request, f'{ruta.numero}: paradas ordenadas por cercanía.')
            elif accion == 'asignar':
                from logistica.models import Conductor
                operador = User.objects.filter(pk=P.get('operador') or 0, is_active=True).first()
                conductor = Conductor.objects.filter(pk=P.get('conductor') or 0, activo=True).first()
                try:  # v1.117.41: fecha de la ruta, editable (sugerida: la pedida en el correo)
                    dia = date.fromisoformat(P['fecha_ruta']) if P.get('fecha_ruta') else None
                except ValueError:
                    raise rr.ErrorRuta('Indique la fecha del recojo.')
                rr.asignar(ruta, operador, P.get('placa', ''), conductor, dia, request.user)
                fecha = ruta.fecha
                messages.success(request, f'{ruta.numero}: asignada a '
                                          f'{(operador.get_full_name() or operador.username) if operador else "nadie"}'
                                          f' · recojo el {ruta.fecha:%d/%m/%Y}'
                                          f'{" · " + ruta.placa if ruta.placa else ""}'
                                          f'{" · " + str(ruta.conductor) if ruta.conductor_id else ""}.')
            elif accion == 'iniciar':
                rr.iniciar(ruta)
                messages.success(request, f'{ruta.numero} en curso: el operador la ve en el celular.')
            elif accion == 'despacho':  # v1.117.59: finalizar la ruta y confirmarla para despacho
                grupos, n = srv.confirmar_despacho(request.user, ruta)
                messages.success(request, f'{ruta.numero} confirmada para despacho: {n} guía(s) al consolidado'
                                          + (f' ({", ".join(g.destino for g in grupos)})' if grupos else '') + '.')
            elif accion == 'eliminar':
                numero = ruta.numero
                rr.eliminar(ruta)
                messages.success(request, f'Ruta {numero} deshecha: sus solicitudes quedan sin ruta.')
        except (rr.ErrorRuta, srv.ErrorOperador) as exc:
            _error(request, exc)
        return redirect(f"{request.path}?fecha={fecha.isoformat()}")
    perfiles = {p.tercero_id: p for p in ClienteLogistico.objects.all()}
    lista = []
    for r in RutaRecojo.objects.filter(fecha=fecha).select_related('operador', 'conductor'):
        paradas = [rr.detalle(s, perfiles.get(s.cliente_id)) for s in r.paradas_en_orden()]
        lista.append({'r': r, 'paradas': paradas, 'kg': sum((d['kg'] for d in paradas), 0),
                      'pedida': rr.fecha_sugerida(r), 'vehiculo': srv.vehiculo_por_placa(r.placa),
                      'bultos': sum(d['bultos'] for d in paradas),
                      'hechas': sum(1 for d in paradas if d['sol'].estado != 'ASIGNADO'),
                      'google': rr.enlace_google(r, paradas), 'origen': rr.origen(r)})
    for x in lista:
        x['entregas'] = rr.entregas(x['paradas'])
    sin_ruta = [rr.detalle(s, perfiles.get(s.cliente_id)) for s in rr.pendientes(fecha)]
    operadores = rr.operadores()
    grupos, _ = srv.tablero()
    return render(request, 'operador_logistico/rutas.html', {
        'fecha': fecha, 'rutas': lista, 'sin_ruta': sin_ruta, 'otros_dias': rr.de_otros_dias(fecha),
        'observadas': rr.observadas().count(), 'operadores': operadores, 'cfg': ConfigOperador.actual(),
        'base': rr.base(), 'planificar': puede(request.user, 'operador_logistico.planificar'),
        'con_salida': len(rr.operadores_libres(fecha)), 'grupos': grupos, 'transportistas': _transportistas(), **_sedes(),
        'vehiculos': Vehiculo.objects.filter(activo=True), 'conductores': Conductor.objects.filter(activo=True),
        'abiertas': [x['r'] for x in lista if x['r'].estado != 'CERRADA']})


@login_required
def ruta_hoja(request, pk):
    """Hoja de ruta impresa: paradas en orden con contacto, bultos y espacio para la firma."""
    from core.models import Empresa
    from . import rutas as rr
    from .models import RutaRecojo
    r = get_object_or_404(RutaRecojo.objects.select_related('operador'), pk=pk)
    perfiles = {p.tercero_id: p for p in ClienteLogistico.objects.all()}
    paradas = [rr.detalle(s, perfiles.get(s.cliente_id)) for s in r.paradas_en_orden()]
    return render(request, 'operador_logistico/ruta_hoja.html', {
        'r': r, 'paradas': paradas, 'empresa': Empresa.actual(), 'cfg': ConfigOperador.actual(),
        'kg': sum((d['kg'] for d in paradas), 0), 'bultos': sum(d['bultos'] for d in paradas),
        'google': rr.enlace_google(r, paradas), 'origen': rr.origen(r)})


@login_required
def operadores_recojo(request):
    """v1.117.16: de dónde sale cada operador de recojo (su casa o punto de partida); la ruta se programa desde ahí."""
    from . import rutas as rr
    from .forms import OperadorRecojoForm
    from .models import OperadorRecojo
    usuarios = rr.operadores()
    fichas = {f.usuario_id: f for f in OperadorRecojo.objects.filter(usuario__in=usuarios)}

    def ficha_de(u):
        f = fichas.get(u.pk)
        if f is None:  # nueva: toma la dirección del trabajador de Planillas, si el usuario es uno
            trabajador = getattr(u, 'trabajador_planilla', None)
            f = OperadorRecojo(usuario=u, direccion=getattr(trabajador, 'direccion', '') or '')
        return f

    filas = []
    for u in usuarios:
        enviado = request.method == 'POST' and request.POST.get('usuario') == str(u.pk)
        form = OperadorRecojoForm(request.POST if enviado else None, instance=ficha_de(u), prefix=f'op{u.pk}')
        if enviado:
            if form.is_valid():
                form.save()
                messages.success(request, f'{u.get_full_name() or u.username}: punto de partida guardado.')
                return redirect('operador_logistico:operadores_recojo')
            messages.error(request, 'Revise los datos del operador.')
        f = form.instance
        filas.append({'u': u, 'form': form, 'salida': rr.salida(f)})
    return render(request, 'operador_logistico/operadores_recojo.html', {
        'filas': filas, 'planificar': puede(request.user, 'operador_logistico.planificar')})


@login_required
def agencias(request):
    """v1.117.49: las agencias de envío (su RUC va como transportista en la guía remitente) y sus sedes: donde los
    operadores de recojo dejan la carga (casi siempre en La Victoria) y donde llega en cada destino. v1.117.50: se
    editan (?editar_agencia= / ?editar_sede=), con su ubigeo."""
    from django.urls import reverse

    from .models import AgenciaEnvio, SedeAgencia
    planificar = puede(request.user, 'operador_logistico.planificar')
    url = reverse('operador_logistico:agencias')
    if request.method == 'POST':
        if not planificar:
            raise PermissionDenied
        P = request.POST.copy()
        # v1.117.52: lo escrito en la casilla Ubigeo manda sobre las listas (antes ganaba la lista y se perdía)
        P['ubigeo'] = (P.get('ubigeo_codigo') or '').strip() or P.get('ubigeo') or ''
        accion = P.get('accion')
        volver = url
        try:
            if accion == 'agencia':
                agencia, creada = srv.registrar_agencia(P.get('ruc'), P.get('razon_social'), P.get('nombre'),
                                                        P.get('telefono'), request.user, P.get('direccion'),
                                                        P.get('ubigeo'))
                messages.success(request, f'Agencia {agencia} {"registrada" if creada else "actualizada"}: agregue '
                                          f'sus sedes abajo.')
            elif accion == 'editar_agencia':
                agencia = get_object_or_404(AgenciaEnvio, pk=P.get('fila') or 0)
                volver = f'{url}?editar_agencia={agencia.pk}#form-agencia'
                srv.editar_agencia(agencia, P.get('razon_social'), P.get('nombre'), P.get('telefono'),
                                   P.get('direccion'), P.get('ubigeo'))
                volver = url
                messages.success(request, f'Agencia {agencia} actualizada.')
            elif accion == 'editar_sede':
                sede = get_object_or_404(SedeAgencia, pk=P.get('fila') or 0)
                volver = f'{url}?editar_sede={sede.pk}#form-sede'
                sede, n = srv.editar_sede(sede, P.get('nombre'), P.get('direccion'), P.get('ubigeo'),
                                          P.get('embarque') == '1', P.get('llegada') == '1', P.get('telefono'))
                volver = url
                messages.success(request, f'Sede {sede.nombre} actualizada ({sede.lugar})'
                                          + (f'; {n} despacho(s) por salir tomaron la nueva dirección.' if n else '.'))
            elif accion == 'sede':
                agencia = AgenciaEnvio.objects.filter(pk=P.get('agencia') or 0, activa=True).first()
                if agencia is None:
                    raise srv.ErrorOperador('Elija la agencia de la sede.')
                sede = srv.agregar_sede(agencia, P.get('nombre'), P.get('direccion'), P.get('ubigeo'),
                                        P.get('embarque') == '1', P.get('llegada') == '1', P.get('telefono'))
                messages.success(request, f'Sede {sede.nombre} de {agencia} agregada ({sede.lugar}).')
            elif accion in ('quitar_sede', 'quitar_agencia'):
                modelo = SedeAgencia if accion == 'quitar_sede' else AgenciaEnvio
                fila = get_object_or_404(modelo, pk=P.get('fila') or 0)
                fila.activa = False  # no se borra: los despachos anteriores la siguen mostrando
                fila.save(update_fields=['activa'])
                messages.success(request, f'{fila} ya no se ofrece al planificar (los despachos anteriores no '
                                          f'cambian).')
        except srv.ErrorOperador as exc:
            _error(request, exc)
        return redirect(volver)
    lista = AgenciaEnvio.objects.filter(activa=True).select_related('tercero').prefetch_related('sedes')
    valor = request.GET.get('editar_agencia', '')
    editar_agencia = AgenciaEnvio.objects.filter(pk=valor, activa=True).select_related('tercero').first()         if valor.isdigit() and planificar else None
    valor = request.GET.get('editar_sede', '')
    editar_sede = SedeAgencia.objects.filter(pk=valor, activa=True).select_related('agencia').first()         if valor.isdigit() and planificar else None
    return render(request, 'operador_logistico/agencias.html', {
        'agencias': [(a, [s for s in a.sedes.all() if s.activa]) for a in lista], 'planificar': planificar,
        'editar_agencia': editar_agencia, 'editar_sede': editar_sede})


@login_required
def operadores_destino(request):
    """v1.117.23: quién recibe en cada destino (departamento o provincia). Al cargar la guía se le propone el operador
    de su provincia o, si no hay, el de su departamento; logística lo cambia al armar la ruta de recojo."""
    from core import ubigeo
    from . import rutas as rr
    from .models import OperadorDestino
    planificar = puede(request.user, 'operador_logistico.planificar')
    if request.method == 'POST':
        if not planificar:
            raise PermissionDenied
        P = request.POST
        try:
            if P.get('accion') == 'quitar':
                OperadorDestino.objects.filter(pk=P.get('fila') or 0).delete()
                messages.success(request, 'Operador de destino quitado.')
            else:
                departamento = (P.get('departamento') or '').strip().upper()
                provincia = (P.get('provincia') or '').strip().upper()
                operador = _operador_post(request)
                if not departamento or operador is None:
                    raise srv.ErrorOperador('Elija el departamento y el operador.')
                fila, creada = OperadorDestino.objects.update_or_create(
                    departamento=departamento, provincia=provincia, usuario=operador,
                    defaults={'direccion': (P.get('direccion') or '').strip()[:250], 'activo': True})
                messages.success(request, f'{fila}: {"agregado" if creada else "actualizado"}.')
        except srv.ErrorOperador as exc:
            _error(request, exc)
        return redirect('operador_logistico:operadores_destino')
    lugares = {}
    for dep, prov, _ in ubigeo.tabla().values():
        lugares.setdefault(dep.upper(), set()).add(prov.upper())
    return render(request, 'operador_logistico/operadores_destino.html', {
        'filas': OperadorDestino.objects.select_related('usuario'), 'operadores': rr.operadores(),
        'departamentos': sorted(lugares), 'provincias': sorted({p for ps in lugares.values() for p in ps}),
        'planificar': planificar})


@login_required
def facturacion(request):
    """v1.117.23: acumulador de órdenes. Las cotizaciones aprobadas de cada cliente del servicio logístico se juntan
    hasta su fecha de corte y se facturan en un solo comprobante por cliente (queda registrado; se envía desde Ventas)."""
    from datetime import date

    from . import facturacion as fac
    from .models import FacturaAcumulada
    hoy = timezone.localdate()
    hasta = min(_fecha_get(request.POST.get('hasta') or request.GET.get('hasta')), hoy)
    emitir = puede(request.user, 'ventas.emitir')
    if request.method == 'POST':
        if not emitir:
            raise PermissionDenied
        filas = []
        for clave in request.POST.getlist('clientes'):
            tercero_id, _, moneda = clave.partition('-')
            cliente = Tercero.objects.filter(pk=tercero_id if tercero_id.isdigit() else 0).first()
            if cliente is None:
                continue
            try:
                corte = date.fromisoformat(request.POST.get(f'corte_{clave}') or '')
            except ValueError:
                corte = hasta
            filas.append((cliente, moneda, min(corte, hoy)))
        if not filas:
            messages.error(request, 'Marque al menos un cliente.')
        else:
            ventas, errores = fac.facturar_varios(filas, request.user)
            if ventas:
                numeros = ', '.join(f'{v.serie}-{v.numero}' for v in ventas)
                messages.success(request, f'{len(ventas)} factura(s) registrada(s): {numeros}. Envíelas a SUNAT '
                                          f'desde Ventas › Comprobantes.')
            for cliente, error in errores:
                messages.error(request, f'{cliente.nombre}: {error}')
        return redirect(f"{request.path}?hasta={hasta.isoformat()}")
    return render(request, 'operador_logistico/facturacion.html', {
        'hasta': hasta, 'hoy': hoy, 'filas': fac.resumen(hasta), 'emitir': emitir,
        'recientes': FacturaAcumulada.objects.select_related('venta', 'cliente').prefetch_related('cotizaciones')[:20]})
