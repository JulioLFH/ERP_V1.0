from collections import OrderedDict
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.messages.views import SuccessMessageMixin
from django.core.paginator import Paginator
from django.db.models import F, Q, Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, ListView, UpdateView

from compras.models import Compra
from finanzas.models import Cuenta
from ventas.models import Venta

from . import tipo_cambio
from .forms import EmpresaForm, FacturacionConfigForm, ProductoForm, SerieForm, TerceroForm, TipoCambioForm
from .models import Almacen, Empresa, FacturacionConfig, Producto, Serie, Tercero, TipoCambio, r2

D0 = Decimal('0')


def _total_pen(qs):
    """Suma total en soles (los mismos importes de la contabilidad), con signo negativo para NC."""
    agg = qs.aggregate(t=Sum('total_pen', filter=~Q(tipo_comprobante='07')),
                       nc=Sum('total_pen', filter=Q(tipo_comprobante='07')))
    return (agg['t'] or D0) - (agg['nc'] or D0)


def _mes_anterior(anio, mes, n):
    mes -= n
    while mes <= 0:
        mes += 12
        anio -= 1
    return anio, mes


@login_required
def dashboard(request):
    hoy = timezone.localdate()
    periodo = hoy.strftime('%Y%m')
    ventas = Venta.objects.filter(estado='REGISTRADO')
    compras = Compra.objects.filter(estado='REGISTRADO')
    ventas_mov, compras_mov = ventas.de_gestion(), compras.de_gestion()

    # una sola consulta por lista (pagos y notas anotados), sin consultas por documento
    por_cobrar = [v for v in ventas.con_saldos().cobrables().exclude(tipo_comprobante='07').select_related('tercero')
                  if v.saldo > 0]
    por_pagar = [c for c in compras.con_saldos().cobrables().exclude(tipo_comprobante='07').select_related('tercero')
                 if c.saldo > 0]

    meses, serie_v, serie_c = [], [], []
    for i in range(5, -1, -1):
        a, m = _mes_anterior(hoy.year, hoy.month, i)
        p = f'{a}{m:02d}'
        meses.append(f'{m:02d}/{a}')
        serie_v.append(float(_total_pen(ventas_mov.filter(periodo=p))))
        serie_c.append(float(_total_pen(compras_mov.filter(periodo=p))))

    top_clientes = (ventas_mov.filter(periodo=periodo).exclude(tipo_comprobante='07')
                    .values('tercero__nombre').annotate(t=Sum('total')).order_by('-t')[:5])
    cuentas = list(Cuenta.objects.filter(activo=True))
    tc = tipo_cambio.obtener(hoy)
    tc_venta = tc.venta if tc else Decimal('1')
    saldo_pen = sum((c.saldo for c in cuentas if c.moneda == 'PEN'), D0)
    saldo_usd = sum((c.saldo for c in cuentas if c.moneda == 'USD'), D0)

    ctx = {
        'tc': tc,
        'saldo_pen': saldo_pen,
        'saldo_usd': saldo_usd,
        'saldo_consolidado': saldo_pen + saldo_usd * tc_venta,
        'ventas_mes': _total_pen(ventas_mov.filter(periodo=periodo)),
        'compras_mes': _total_pen(compras_mov.filter(periodo=periodo)),
        'total_cobrar': sum((v.saldo_pen for v in por_cobrar), D0),
        'total_pagar': sum((c.saldo_pen for c in por_pagar), D0),
        'cuentas': cuentas,
        'vencidos_cobrar': sorted([v for v in por_cobrar if v.dias_vencido > 0], key=lambda d: -d.dias_vencido)[:6],
        'vencidos_pagar': sorted([c for c in por_pagar if c.dias_vencido >= -7],
                                 key=lambda d: d.fecha_vencimiento or d.fecha_emision)[:6],
        'stock_bajo': Producto.objects.filter(activo=True, tipo='BIEN', es_plantilla=False,
                                              stock__lte=F('stock_minimo'))[:6],
        'top_clientes': top_clientes,
        'chart': {'meses': meses, 'ventas': serie_v, 'compras': serie_c},
    }
    return render(request, 'core/dashboard.html', ctx)


@login_required
def home(request):
    """Pantalla de aplicaciones (como el inicio de Odoo)."""
    request.session.pop('modulo', None)
    from .modulos import modulos_del_usuario
    from .permisos import puede
    mods = modulos_del_usuario(request.user)
    insignias, ayudas = {}, {}  # contador en el ícono del módulo y su detalle al pasar el mouse
    if puede(request.user, 'portal_proveedores.aprobar'):  # portal de proveedores con sus contadores (PORT-08)
        from proveedores.tablero import pendientes, resumen
        filas, ultimo = resumen()
        insignias['portal_proveedores'] = pendientes(filas)
        ayudas['portal_proveedores'] = '\n'.join([f'{f[1]}: {f[2]}' for f in filas if f[2]] + (
            [f'Último ingreso de un proveedor: {timezone.localtime(ultimo):%d/%m/%Y %H:%M}'] if ultimo else []))
    from colaboracion import servicios as colaboracion
    if 'conversaciones' in mods:
        insignias['conversaciones'] = sum(colaboracion.no_leidos(request.user).values())
    if 'actividades' in mods:
        insignias['actividades'] = colaboracion.vencidas_y_hoy(request.user)
    from .modulos import MODULOS, nuevos
    recientes = nuevos()
    tiles = [{**m, 'insignia': insignias.get(m['clave']) or 0, 'ayuda': ayudas.get(m['clave'], ''),
              'nuevo': m['clave'] in recientes} for m in MODULOS if m['clave'] in mods]
    return render(request, 'core/home.html', {'tiles': tiles, 'hay_nuevos': any(t['nuevo'] for t in tiles)})


@login_required
def buscar(request):
    """Buscador general: una palabra en todos los módulos que el usuario puede abrir (core/busqueda.py). Con
    ?formato=json devuelve los primeros resultados para la lista que se abre mientras se escribe."""
    from .busqueda import MINIMO, buscar as buscar_en_todo, menus
    q = (request.GET.get('q') or '').strip()[:80]
    if request.GET.get('formato') == 'json':  # la paleta (Ctrl + K): menús y módulos, y luego los registros
        grupos = buscar_en_todo(request.user, q)
        return JsonResponse({'q': q, 'menus': menus(request.user, q), 'grupos': [
            {'titulo': g['titulo'], 'icono': g['icono'],
             'filas': [{'texto': t, 'detalle': d, 'url': u} for t, d, u in g['filas'][:4]]} for g in grupos]})
    grupos = buscar_en_todo(request.user, q)
    return render(request, 'core/buscar.html', {'q': q, 'grupos': grupos, 'minimo': MINIMO,
                                                'menus': menus(request.user, q) if q else [],
                                                'total': sum(len(g['filas']) for g in grupos)})


@login_required
def empresa_config(request):
    empresa = Empresa.actual()
    form = EmpresaForm(request.POST or None, request.FILES or None, instance=empresa)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Datos de la empresa actualizados.')
        return redirect('empresa')
    return render(request, 'core/empresa.html', {'form': form, 'titulo': 'Datos de la empresa'})


@login_required
@require_POST
def consulta_ruc(request):
    """Datos del padrón RUC de SUNAT para completar la ficha de la empresa o de un cliente / proveedor (POST: el
    token no va en la URL). Si el RUC ya es un cliente / proveedor registrado, lo indica."""
    from django.urls import reverse

    from .padron_ruc import ErrorPadron, consultar
    try:
        datos = consultar(request.POST.get('ruc'), request.POST.get('token'))
    except ErrorPadron as exc:
        return JsonResponse({'ok': False, 'error': str(exc)})
    if request.POST.get('contexto') != 'empresa':
        otro = Tercero.objects.filter(numero_doc=datos['ruc'])
        if (request.POST.get('excluir') or '').isdigit():
            otro = otro.exclude(pk=int(request.POST['excluir']))
        otro = otro.first()
        if otro:
            datos['registrado'] = {'nombre': otro.nombre, 'url': reverse('tercero_editar', args=[otro.pk])}
    return JsonResponse({'ok': True, **datos})


@login_required
def facturacion_config(request):
    cfg = FacturacionConfig.actual()
    if request.method == 'POST' and request.POST.get('accion') == 'probar':
        from .sunat import probar_conexion
        ok, mensaje = probar_conexion()
        (messages.success if ok else messages.error)(request, mensaje)
        return redirect('facturacion')
    if request.method == 'POST' and request.POST.get('accion') == 'certificado_prueba':
        # el botón está en el formulario: vale lo elegido en pantalla aunque aún no se haya guardado (p. ej. «Ninguno»
        # guardado y SUNAT · Pruebas elegido): se guarda SUNAT en beta y se genera el certificado
        proveedor = request.POST.get('proveedor') or cfg.proveedor
        entorno = request.POST.get('entorno') or ('BETA' if 'proveedor' in request.POST else cfg.entorno)
        if proveedor != 'SUNAT' or entorno != 'BETA':
            messages.error(request, 'El certificado de prueba solo sirve con SUNAT directo en el entorno de pruebas '
                                    '(beta).')
        else:
            if (cfg.proveedor, cfg.entorno) != ('SUNAT', 'BETA'):
                cfg.proveedor, cfg.entorno = 'SUNAT', 'BETA'
                cfg.save(update_fields=['proveedor', 'entorno'])
            from .sunat_directo import generar_certificado_prueba
            generar_certificado_prueba(cfg)
            messages.success(request, 'Facturación en pruebas (beta de SUNAT) con un certificado de prueba generado: '
                                      'lo que se envíe no tiene validez tributaria.')
        return redirect('facturacion')
    form = FacturacionConfigForm(request.POST or None, request.FILES or None, instance=cfg)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Configuración de facturación electrónica guardada.')
        return redirect('facturacion')
    lista = None
    if cfg.proveedor == 'SUNAT':
        from .sunat_directo import lista_produccion
        lista = lista_produccion(cfg)
    return render(request, 'core/facturacion.html', {'form': form, 'cfg': cfg, 'lista': lista})


@login_required
def correo_config(request):
    from .correo import ErrorCorreo, enviar
    from .forms import CorreoConfigForm
    from .models import CorreoConfig
    cfg = CorreoConfig.actual()
    if request.method == 'POST' and request.POST.get('accion') == 'probar':
        destino = request.POST.get('destino', '').strip() or request.user.email
        try:
            enviar([destino], f'Prueba de correo - {settings.ERP_NOMBRE}', 'proveedores/correo_prueba.html',
                   {'usuario': request.user})
            messages.success(request, f'Correo de prueba enviado a {destino}.')
        except ErrorCorreo as exc:
            messages.error(request, str(exc))
        return redirect('correo')
    form = CorreoConfigForm(request.POST or None, instance=cfg)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Configuración de correo guardada.')
        return redirect('correo')
    return render(request, 'core/correo.html', {'form': form, 'cfg': cfg})


# ---------------------------------------------------------------- auditoría
@login_required
def auditoria(request):
    return consulta_bitacora(request)


# Registros de cada módulo en la bitácora: 'app.' = toda la aplicación, 'app.Modelo' = solo ese registro
MODELOS_DEL_MODULO = {
    'crm': ['ventas.Oportunidad', 'ventas.ActividadCRM', 'ventas.ContactoCliente', 'ventas.CasoPostventa',
            'ventas.Campana', 'ventas.EquipoVenta', 'ventas.MetaVenta', 'ventas.ContratoServicio',
            'ventas.ConsentimientoDatos', 'ventas.ConfigCRM'],
    'ventas': ['ventas.'],
    'compras': ['compras.', 'proveedores.'],
    'inventario': ['inventario.Operacion', 'inventario.TipoOperacion', 'inventario.CierreKardex', 'core.Producto',
                   'core.Almacen', 'core.Ubicacion'],
    'manufactura': ['produccion.'],
    'planificacion': ['produccion.PlanDemanda'],
    'control_calidad': ['produccion.InspeccionCalidad', 'produccion.ParametroCalidad', 'produccion.CertificadoAnalisis'],
    'mantenimiento': ['produccion.Equipo', 'produccion.PlanMantenimiento', 'produccion.OrdenMantenimiento', 'flota.'],
    'costos': ['produccion.CostoEstandar', 'produccion.LiquidacionCosto', 'produccion.ActividadABC'],
    'activos': ['activos.'],
    'planillas': ['planillas.'],
    'requerimientos': ['inventario.RequerimientoInterno'],
    'rendiciones': ['finanzas.Rendicion', 'finanzas.LineaGasto', 'finanzas.CategoriaGasto', 'finanzas.PoliticaGasto',
                    'finanzas.ReglaAprobacion', 'finanzas.EntregaRendir', 'finanzas.GastoRendicion',
                    'finanzas.TarjetaCorporativa', 'finanzas.Proyecto', 'finanzas.ConfigRendicion'],
    'logistica': ['logistica.'],
    'tesoreria': ['finanzas.Movimiento', 'finanzas.Cuenta', 'finanzas.Cheque', 'finanzas.PagoMasivo',
                  'finanzas.DepositoDetraccion'],
    'finanzas': ['finanzas.Letra', 'finanzas.CanjeLetras', 'finanzas.Prestamo'],
    'contabilidad': ['contabilidad.'],
    # REQ-05: el SIRE, las detracciones y el cronograma de vencimientos
    'sunat': ['core.PropuestaSIRE', 'finanzas.DepositoDetraccion', 'core.CronogramaSunat'],
    'contactos': ['core.Tercero'],
    'ajustes': ['core.Empresa', 'core.FacturacionConfig', 'core.CorreoConfig', 'core.PerfilUsuario', 'auth.User',
                'core.Serie'],
    # v1.83
    'toma_pedido': ['ventas.Cotizacion'],
    'portal_proveedores': ['proveedores.'],
    'codigo_barras': ['core.Producto'],
    'presupuestos': ['contabilidad.Presupuesto', 'contabilidad.PresupuestoLinea'],
    'proyectos': ['colaboracion.Proyecto', 'colaboracion.Tarea'],
    'empleados': ['planillas.Trabajador', 'planillas.Contrato', 'planillas.DocumentoLegajo',
                  'planillas.MovimientoPersonal', 'planillas.Puesto', 'planillas.UnidadOrganizativa', 'planillas.Turno',
                  'planillas.Marcacion'],
    'tiempo_personal': ['planillas.Vacacion'],
    'distribucion': ['distribucion.'],
    'flota': ['flota.', 'logistica.Vehiculo', 'logistica.Conductor'],
    'calendario': ['colaboracion.Evento'],
    'actividades': ['colaboracion.Pendiente'],
}


def _filtro_modelos(prefijos):
    filtro = Q()
    for p in prefijos:
        filtro |= Q(modelo__startswith=p) if p.endswith('.') else Q(modelo=p)
    return filtro


def consulta_bitacora(request, app=None, titulo='Bitácora de auditoría', volver=None, modelos=None, ocultos=None):
    """Bitácora con filtros y Excel; con `app` (o la lista `modelos`) solo los registros de esa parte del sistema
    (p. ej. el log de modificaciones de un módulo)."""
    from django.contrib.auth.models import User
    from .models import Bitacora
    prefijos = modelos or ([f'{app}.'] if app else None)
    qs = Bitacora.objects.select_related('usuario')
    if prefijos:
        qs = qs.filter(_filtro_modelos(prefijos))
    f = request.GET
    usuarios = [u for u in f.getlist('usuario') if u.isdigit()]  # PLAT-13: varios valores por filtro
    if usuarios:
        qs = qs.filter(usuario_id__in=usuarios)
    for campo in ('accion', 'modelo'):
        valores = [v for v in f.getlist(campo) if v]
        if valores:
            qs = qs.filter(**{f'{campo}__in': valores})
    if f.get('objeto'):
        qs = qs.filter(objeto_id=f['objeto'])
    if f.get('desde'):
        qs = qs.filter(fecha__date__gte=f['desde'])
    if f.get('hasta'):
        qs = qs.filter(fecha__date__lte=f['hasta'])
    q = f.get('q', '').strip()
    if q:
        qs = qs.filter(Q(objeto__icontains=q) | Q(motivo__icontains=q) | Q(objeto_id=q))
    if f.get('formato') == 'excel':
        from .auditoria import mostrar_valor as mv
        from .utils import excel_response
        filas = [[timezone.localtime(b.fecha).strftime('%d/%m/%Y %H:%M'),
                  b.usuario.username if b.usuario else 'Sistema', b.get_accion_display(), b.modelo_nombre, b.objeto,
                  b.motivo, '; '.join(f'{k}: {mv(v[0])} → {mv(v[1])}' for k, v in b.cambios.items()
                                      if isinstance(v, list) and len(v) == 2), b.ip] for b in qs[:20000]]
        return excel_response('Auditoria' if not prefijos else 'Log_de_modificaciones', titulo,
                              ['Fecha', 'Usuario', 'Acción', 'Tipo', 'Registro', 'Motivo', 'Cambios', 'IP'], filas)
    tipos = Bitacora.objects.values_list('modelo', 'modelo_nombre').distinct().order_by('modelo_nombre')
    if prefijos:
        tipos = tipos.filter(_filtro_modelos(prefijos))
    return render(request, 'core/auditoria.html', {
        'page_obj': Paginator(qs, 100).get_page(f.get('page')), 'usuarios': User.objects.order_by('username'),
        'acciones': Bitacora.ACCIONES, 'modelos': sorted(set(tipos), key=lambda m: m[1]), 'q': q,
        'titulo': titulo, 'volver': volver, 'ocultos': ocultos or {}})


@login_required
def modificaciones(request):
    """Log de modificaciones de un módulo (?modulo=ventas): solo el administrador."""
    from .modulos import POR_CLAVE
    if not request.user.is_superuser:
        return render(request, 'core/sin_acceso.html',
                      {'motivo': 'Solo un administrador puede ver el log de modificaciones.'}, status=403)
    clave = request.GET.get('modulo', '')
    if clave not in MODELOS_DEL_MODULO:
        clave = request.session.get('modulo', 'ventas') if request.session.get('modulo') in MODELOS_DEL_MODULO \
            else 'ventas'
    return consulta_bitacora(request, titulo=f'Log de modificaciones · {POR_CLAVE[clave]["nombre"]}',
                             modelos=MODELOS_DEL_MODULO[clave], ocultos={'modulo': clave})


# ---------------------------------------------------------------- respaldo
@login_required
def respaldo(request):
    """Copia completa de los datos (JSON comprimido) para guardarla fuera del servidor. Solo administradores."""
    if not request.user.is_superuser:
        return render(request, 'core/sin_acceso.html', {'motivo': 'Solo un administrador puede descargar el respaldo.'},
                      status=403)
    if request.method == 'POST':
        import gzip
        import io
        from django.core.management import call_command
        from django.http import HttpResponse
        salida = io.StringIO()
        call_command('dumpdata', '--natural-foreign', '--natural-primary', '--indent', '0',
                     '--exclude', 'contenttypes', '--exclude', 'auth.permission', '--exclude', 'sessions',
                     '--exclude', 'admin.logentry', stdout=salida)
        datos = gzip.compress(salida.getvalue().encode('utf-8'))
        resp = HttpResponse(datos, content_type='application/gzip')
        nombre = f'respaldo_ceiba_{timezone.localtime():%Y%m%d_%H%M}.json.gz'
        resp['Content-Disposition'] = f'attachment; filename="{nombre}"'
        return resp
    return render(request, 'core/respaldo.html')


# ---------------------------------------------------------------- carga masiva
@login_required
def carga_masiva(request):
    from . import carga_masiva as cm
    from .modulos import modulos_del_usuario, puede_ver_costos
    mods = modulos_del_usuario(request.user)
    permitidos = OrderedDict((k, d) for k, d in cm.DEFINICIONES.items()
                             if (set(d['modulos']) & mods or 'ajustes' in mods)
                             and (not d.get('costos') or puede_ver_costos(request.user))
                             and (not d.get('solo_admin') or request.user.is_superuser))  # usuarios y perfiles
    if not permitidos:
        messages.error(request, 'No tiene permiso para cargas masivas.')
        return redirect('home')
    tipo = request.POST.get('tipo') or request.GET.get('tipo') or next(iter(permitidos))
    if tipo not in permitidos:
        if tipo == 'saldos':
            messages.info(request, 'Los saldos iniciales requieren el permiso "Ver costos de inventario".')
        tipo = next(iter(permitidos))
    if request.GET.get('plantilla'):
        from django.http import HttpResponse
        resp = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp['Content-Disposition'] = f'attachment; filename="plantilla_{tipo}.xlsx"'
        cm.plantilla(tipo).save(resp)
        return resp
    ctx = {'definiciones': permitidos, 'tipo': tipo, 'definicion': permitidos[tipo]}
    accion = request.POST.get('accion')
    from .permisos import puede
    if tipo == 'listas_precios' and request.method == 'POST' and not puede(request.user, 'ventas.precios'):
        messages.error(request, 'Acción no permitida. Su usuario no tiene permiso para mantener listas de precios y '
                                'descuentos. Pida al administrador que se lo asigne en Ajustes > Usuarios y permisos.')
        return redirect(f"{request.path}?tipo={tipo}")
    if request.method == 'POST' and accion == 'validar':
        archivo = request.FILES.get('archivo')
        if not archivo:
            messages.error(request, 'Seleccione el archivo Excel.')
        else:
            actualizar = bool(request.POST.get('actualizar'))
            try:
                filas, errores = cm.validar(archivo, tipo, actualizar)
            except cm.ErrorFila as exc:
                messages.error(request, str(exc))
            else:
                if not errores and filas:
                    import base64
                    archivo.seek(0)
                    # el Excel queda como sustento de los saldos que se carguen
                    request.session['carga_masiva'] = {'tipo': tipo, 'filas': filas, 'archivo': archivo.name,
                                                       'datos': base64.b64encode(archivo.read()).decode(),
                                                       'actualizar': actualizar}
                else:
                    request.session.pop('carga_masiva', None)
                # archivos grandes: se muestran los errores y una muestra de las filas válidas
                muestra = filas if len(filas) <= 1000 else (
                    [f for f in filas if f.get('error')][:1000] + [f for f in filas if not f.get('error')][:300])
                ctx.update(filas=muestra, total_filas=len(filas), errores=errores, validas=len(filas) - errores,
                           archivo=archivo.name, actualizar=actualizar)
                if tipo == 'cuentas' and actualizar:  # el plan se reemplaza: cuántas cuentas salen
                    from contabilidad.models import CuentaContable
                    ctx['fuera_del_plan'] = CuentaContable.objects.exclude(
                        codigo__in=[f['codigo'] for f in filas if f.get('codigo')]).count()
    elif request.method == 'POST' and accion == 'confirmar':
        pendiente = request.session.pop('carga_masiva', None)
        if not pendiente or pendiente['tipo'] != tipo:
            messages.error(request, 'Vuelva a validar el archivo antes de cargarlo.')
        else:
            try:
                import base64
                adjunto = (base64.b64decode(pendiente['datos']), pendiente['archivo']) if pendiente.get('datos') else None
                resumen = cm.cargar(tipo, pendiente['filas'], request.user, adjunto,
                                    actualizar=pendiente.get('actualizar', False))
                messages.success(request, f'Carga completada ({pendiente["archivo"]}): {resumen}')
            except Exception as exc:  # p. ej. kardex cerrado o datos cambiados desde la validación
                messages.error(request, f'No se cargó nada: {exc}')
        return redirect(f"{request.path}?tipo={tipo}")
    return render(request, 'core/carga_masiva.html', ctx)


# ---------------------------------------------------------------- tipo de cambio
@login_required
def tipos_cambio(request):
    form = TipoCambioForm(request.POST or None, initial={'fecha': timezone.localdate()})
    periodo = (request.GET.get('periodo') or request.POST.get('periodo') or '').replace('-', '')
    if not (len(periodo) == 6 and periodo.isdigit() and 1 <= int(periodo[4:]) <= 12):
        periodo = ''
    if request.method == 'POST':
        if request.POST.get('accion') == 'periodo':  # REQ-07: un mes completo de una vez
            if not periodo or periodo > timezone.localdate().strftime('%Y%m'):
                messages.error(request, 'Elija un mes que ya haya empezado.')
                return redirect('tipos_cambio')
            r = tipo_cambio.descargar_periodo(periodo, reemplazar_manual=bool(request.POST.get('reemplazar')))
            texto = f'{periodo[4:]}/{periodo[:4]}'
            if r['ok']:
                messages.success(request, f'{texto}: {r["ok"]} día(s) descargados de {" / ".join(sorted(r["fuentes"]))}.'
                                 + (f' {len(r["sin_publicar"])} día(s) sin publicación (fines de semana y feriados) '
                                    f'usan el último día publicado.' if r['sin_publicar'] else ''))
            if r['error']:
                messages.error(request, r['error'] + ' Vuelva a intentar en unos minutos o regístrelo manualmente.')
            elif not r['ok']:
                messages.info(request, f'{texto}: no hubo días nuevos para descargar.')
            return redirect(f'{reverse("tipos_cambio")}?periodo={periodo}')
        if 'actualizar' in request.POST:
            dias = int(request.POST.get('dias') or 7)
            ok, fuentes = 0, set()
            for i in range(min(dias, 60)):
                f = timezone.localdate() - timedelta(days=i)
                valores = tipo_cambio.consultar_sunat(f)
                if valores:
                    fuente = valores[2] if len(valores) > 2 else 'SUNAT'
                    TipoCambio.objects.update_or_create(fecha=f, defaults={
                        'compra': valores[0], 'venta': valores[1], 'fuente': fuente})
                    fuentes.add(fuente)
                    ok += 1
            if ok:
                messages.success(request, f'{ok} días actualizados desde {" / ".join(sorted(fuentes))}.')
                if tipo_cambio.fuente_actual()[0] == 'SBS' and fuentes == {'SUNAT'}:
                    messages.warning(request, 'La SBS (Decolecta) no respondió: se usó SUNAT. Revise el token en '
                                              'el panel de servicios (pestaña Ajustes).')
            else:
                messages.error(request, 'No se pudo consultar el tipo de cambio (sin conexión o servicio no '
                                        'disponible). Puede registrarlo manualmente.')
            return redirect('tipos_cambio')
        if form.is_valid():
            d = form.cleaned_data
            anterior = TipoCambio.objects.filter(fecha=d['fecha']).first()
            tc, _ = TipoCambio.objects.update_or_create(fecha=d['fecha'], defaults={
                'compra': d['compra'], 'venta': d['venta'], 'fuente': 'MANUAL'})
            messages.success(request, 'Tipo de cambio guardado.')
            if anterior and (anterior.compra, anterior.venta) != (d['compra'], d['venta']):
                # FIN-05: la corrección queda en la bitácora (quién, antes y después)
                from .auditoria import registrar
                registrar('MODIFICAR', tc, {'Compra': [str(anterior.compra), str(d['compra'])],
                                            'Venta': [str(anterior.venta), str(d['venta'])]},
                          f'Corrección del tipo de cambio ({anterior.fuente} → manual)')
                from compras.models import Compra
                from ventas.models import Venta
                n = (Compra.objects.filter(moneda='USD', fecha_emision=d['fecha']).exclude(estado='ANULADO').count()
                     + Venta.objects.filter(moneda='USD', fecha_emision=d['fecha']).exclude(estado='ANULADO').count())
                if n:
                    messages.warning(request, f'Hay {n} comprobante(s) en dólares del {d["fecha"]:%d/%m/%Y}: conservan '
                                              f'el tipo de cambio con que se registraron; revíselos si deben cambiar.')
            return redirect('tipos_cambio')
    dias = []
    if periodo:  # REQ-07: el periodo completo, con los días sin publicación y el valor que usan
        registrados = {t.fecha: t for t in TipoCambio.objects.filter(fecha__year=int(periodo[:4]),
                                                                      fecha__month=int(periodo[4:]))}
        previo = TipoCambio.objects.filter(fecha__lt=f'{periodo[:4]}-{periodo[4:]}-01').first()
        for f in tipo_cambio.dias_del_periodo(periodo):
            t = registrados.get(f)
            dias.append({'fecha': f, 'tc': t, 'usa': None if t else previo})
            previo = t or previo
        dias.reverse()
    return render(request, 'core/tipos_cambio.html', {
        'form': form, 'tipos': [] if periodo else TipoCambio.objects.all()[:90], 'dias': dias,
        'periodo': periodo, 'periodo_input': f'{periodo[:4]}-{periodo[4:]}' if periodo else
        timezone.localdate().strftime('%Y-%m'),
        'hoy': tipo_cambio.obtener(timezone.localdate()), 'fuente': tipo_cambio.fuente_actual()[0]})


@login_required
def tipo_cambio_api(request):
    """JSON para autocompletar el T.C. en los formularios (?fecha=AAAA-MM-DD)."""
    try:
        fecha = date.fromisoformat(request.GET.get('fecha', ''))
    except ValueError:
        fecha = timezone.localdate()
    tc = tipo_cambio.obtener(fecha)
    if not tc:
        return JsonResponse({'ok': False, 'mensaje': 'Sin tipo de cambio registrado'}, status=404)
    return JsonResponse({'ok': True, 'fecha': tc.fecha.isoformat(), 'compra': str(tc.compra),
                         'venta': str(tc.venta), 'fuente': tc.fuente})


# ---------------------------------------------------------------- CRUD genérico
class ListaGenerica(LoginRequiredMixin, ListView):
    template_name = 'core/lista.html'
    paginate_by = 50
    titulo = ''
    columnas = []
    url_nuevo = url_editar = ''
    buscar_en = []
    filtros = {}

    def get_queryset(self):
        qs = super().get_queryset()
        q = self.request.GET.get('q', '').strip()
        if q and self.buscar_en:
            cond = Q()
            for campo in self.buscar_en:
                cond |= Q(**{f'{campo}__icontains': q})
            qs = qs.filter(cond)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(titulo=self.titulo, columnas=self.get_columnas(), url_nuevo=self.url_nuevo,
                   url_editar=self.url_editar, q=self.request.GET.get('q', ''))
        return ctx

    def get_columnas(self):
        return self.columnas

    def get(self, request, *args, **kwargs):
        if request.GET.get('formato') == 'excel':  # la lista completa con los filtros aplicados
            from .utils import excel_response
            columnas = self.get_columnas()
            filas = []
            for obj in self.get_queryset():
                fila = []
                for _, campo in columnas:
                    v = obj
                    for parte in campo.split('.'):
                        v = getattr(v, parte, '')
                        v = v() if callable(v) else v
                    if isinstance(v, bool):
                        v = 'Sí' if v else 'No'
                    elif v is not None and not isinstance(v, (int, float, Decimal, str)):
                        v = str(v)
                    fila.append(v)
                filas.append(fila)
            return excel_response(self.titulo[:40], self.titulo, [c for c, _ in columnas], filas)
        return super().get(request, *args, **kwargs)


class FormGenerico(LoginRequiredMixin, SuccessMessageMixin):
    template_name = 'core/form.html'
    titulo = ''
    success_message = 'Registro guardado correctamente.'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['titulo'] = self.titulo
        return ctx


class TerceroLista(ListaGenerica):
    model = Tercero
    titulo = 'Clientes y proveedores'
    columnas = [('Tipo', 'get_tipo_display'), ('Doc.', 'get_tipo_doc_display'), ('Número', 'numero_doc'),
                ('Nombre / Razón social', 'nombre'), ('Teléfono', 'telefono'), ('Email', 'email'), ('Activo', 'activo')]
    url_nuevo, url_editar = 'tercero_nuevo', 'tercero_editar'
    buscar_en = ['nombre', 'numero_doc']
    template_name = 'core/terceros.html'

    def get_queryset(self):
        qs = super().get_queryset()
        tipo = self.request.GET.get('tipo')
        if tipo in ('CLIENTE', 'PROVEEDOR'):
            qs = qs.filter(tipo__in=[tipo, 'AMBOS'])
        return qs


class TerceroNuevo(FormGenerico, CreateView):
    model, form_class, titulo = Tercero, TerceroForm, 'Nuevo cliente / proveedor'
    template_name = 'core/tercero_form.html'
    success_url = reverse_lazy('terceros')

    def get_initial(self):
        inicial = {'tipo': self.request.GET.get('tipo', 'CLIENTE')}
        ruc = (self.request.GET.get('ruc') or '').strip()
        if ruc.isdigit() and len(ruc) == 11:  # desde Consulta RUC: los datos del padrón que ya se consultaron
            from .models import ConsultaRUC
            inicial.update(tipo_doc='6', numero_doc=ruc)
            c = ConsultaRUC.objects.filter(ruc=ruc).order_by('-id').first()
            if c is not None:
                inicial.update(nombre=c.razon_social[:200], direccion=c.direccion[:250], ubigeo=c.ubigeo)
        return inicial

    # Alta desde un documento (factura, cotización, OC): la ficha se abre en otra ventana (?popup=1&campo=id_tercero)
    # para no perder lo ya llenado; al guardar, esa ventana le pasa el nuevo contacto al selector y se cierra.
    def _en_ventana(self):
        return self.request.GET.get('popup') == '1'

    def dispatch(self, request, *args, **kwargs):
        respuesta = super().dispatch(request, *args, **kwargs)
        if self._en_ventana():
            # v1.117.58: se muestra sobrepuesta dentro del mismo documento (un marco del propio ERP): solo para esta
            # ficha y solo desde el mismo sitio; el resto del sistema sigue sin poder mostrarse dentro de otra página
            from django.conf import settings
            respuesta['X-Frame-Options'] = 'SAMEORIGIN'
            if settings.CONTENT_SECURITY_POLICY:
                respuesta['Content-Security-Policy'] = settings.CONTENT_SECURITY_POLICY.replace(
                    "frame-ancestors 'none'", "frame-ancestors 'self'").replace(
                    '{nonce}', getattr(request, 'csp_nonce', ''))
        return respuesta

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['en_ventana'] = self._en_ventana()
        return ctx

    def form_valid(self, form):
        if not self._en_ventana():
            return super().form_valid(form)
        import re
        self.object = form.save()
        campo = self.request.GET.get('campo', '')
        datos = {'tipo': 'ceiba:tercero', 'id': self.object.pk, 'texto': str(self.object),
                 'campo': campo if re.fullmatch(r'[\w-]{1,60}', campo) else ''}
        return render(self.request, 'core/tercero_guardado.html', {'datos': datos, 'tercero': self.object,
                                                                    'en_ventana': True})


class TerceroEditar(FormGenerico, UpdateView):
    model, form_class, titulo = Tercero, TerceroForm, 'Editar cliente / proveedor'
    template_name = 'core/tercero_form.html'
    success_url = reverse_lazy('terceros')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        t = self.object
        nombres = {c: str(Tercero._meta.get_field(c).verbose_name) for c in t.cambio_bancario}
        ctx['cambio_bancario_filas'] = [(nombres[c].capitalize(), getattr(t, c), v) for c, v in t.cambio_bancario.items()]
        from .modulos import modulo_activo
        if modulo_activo('operador_logistico') and t.tipo in ('CLIENTE', 'AMBOS'):
            from operador_logistico.models import ClienteLogistico
            perfil = ClienteLogistico.objects.filter(tercero=t).first() or ClienteLogistico(tercero=t)
            ctx['servicio_logistico'] = {'habilitado': perfil.habilitado,
                                         'autorizados': perfil.autorizados.count() if perfil.pk else 0}
        return ctx

    def form_valid(self, form):
        respuesta = super().form_valid(form)
        if getattr(form, 'cambio_bancario_pendiente', False):
            messages.warning(self.request, 'El cambio de cuenta bancaria quedó por aprobar: otro usuario con el permiso '
                                           '«Cambiar y aprobar las cuentas bancarias» debe aprobarlo; mientras tanto '
                                           'se le paga a la cuenta anterior.')
        return respuesta


@login_required
def tercero_banco(request, pk):
    """SEG-10: otro usuario aprueba (o rechaza) el cambio de cuenta bancaria del contacto."""
    from .auditoria import registrar
    t = get_object_or_404(Tercero, pk=pk)
    if request.method == 'POST' and t.cambio_bancario:
        if t.cambio_bancario_por_id == request.user.pk:
            messages.error(request, 'Quien pidió el cambio no lo aprueba: lo aprueba otro usuario (doble control).')
        elif request.POST.get('accion') == 'aprobar':
            anterior = {c: getattr(t, c) for c in t.cambio_bancario}
            for c, v in t.cambio_bancario.items():
                setattr(t, c, v)
            nuevo = dict(t.cambio_bancario)
            t.cambio_bancario, t.cambio_bancario_por, t.cambio_bancario_en = {}, None, None
            t.save()
            registrar('MODIFICAR', t, {c: [anterior[c], v] for c, v in nuevo.items()},
                      'Cambio de cuenta bancaria aprobado (doble control)')
            messages.success(request, f'Cuenta bancaria de {t.nombre} actualizada.')
        else:
            registrar('MODIFICAR', t, {'cambio_bancario': [str(t.cambio_bancario), 'rechazado']},
                      f'Cambio de cuenta bancaria rechazado: {request.POST.get("motivo", "")[:200]}')
            t.cambio_bancario, t.cambio_bancario_por, t.cambio_bancario_en = {}, None, None
            t.save(update_fields=['cambio_bancario', 'cambio_bancario_por', 'cambio_bancario_en'])
            messages.info(request, 'Cambio de cuenta bancaria rechazado.')
    return redirect('tercero_editar', pk)


class ProductoLista(ListaGenerica):
    model = Producto
    titulo = 'Productos y servicios (almacén)'
    columnas = [('Código', 'codigo'), ('Nombre', 'nombre'), ('Tipo', 'get_clase_display'), ('U.M.', 'unidad'),
                ('Precio', 'precio_referencia'), ('Costo prom.', 'costo_promedio'), ('Stock', 'stock'),
                ('Valorizado', 'valorizado')]
    url_nuevo, url_editar = 'producto_nuevo', 'producto_editar'
    buscar_en = ['codigo', 'nombre', 'marca', 'codigo_barras']
    template_name = 'core/productos.html'

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.GET.get('clase'):
            qs = qs.filter(clase=self.request.GET['clase'])
        return qs

    def get_columnas(self):
        from .modulos import puede_ver_costos
        if puede_ver_costos(self.request.user):
            return self.columnas
        return [c for c in self.columnas if c[1] not in ('costo_promedio', 'valorizado')]

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['clases'] = Producto.CLASES
        return ctx


class ProductoNuevo(FormGenerico, CreateView):
    model, form_class, titulo = Producto, ProductoForm, 'Nuevo producto / servicio'
    template_name = 'core/producto_form.html'
    success_url = reverse_lazy('productos')

    def get_initial(self):
        # MAE-01: lo que se compra y se vende según la clase (la materia prima no se vende; lo fabricado no se compra)
        clase = self.request.GET.get('clase', 'MERCADERIA')
        return {'clase': clase,
                'puede_venderse': clase not in ('MATERIA_PRIMA', 'SUMINISTRO', 'ENVASE', 'SEMIELABORADO'),
                'puede_comprarse': clase not in ('PRODUCTO_TERMINADO', 'SEMIELABORADO')}

    def form_valid(self, form):
        for aviso in getattr(form, 'avisos', []):  # AUD-10
            messages.warning(self.request, aviso)
        return super().form_valid(form)


class ProductoEditar(FormGenerico, UpdateView):
    model, form_class, titulo = Producto, ProductoForm, 'Editar producto / servicio'
    template_name = 'core/producto_form.html'
    success_url = reverse_lazy('productos')

    def form_valid(self, form):
        for aviso in getattr(form, 'avisos', []):  # AUD-10: se graba, pero se avisa lo que no se usará
            messages.warning(self.request, aviso)
        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['variantes'] = self.object.variantes.order_by('codigo') if self.object.es_plantilla else []
        ctx['registros_info'] = self.object.registros_info.select_related('proveedor').order_by(
            '-preferido', '-activo', '-compras')
        p = self.object
        if p.es_inventariable:
            ctx['almacenes_producto'] = _almacenes_producto(p)
            from .modulos import puede_ver_costos
            if puede_ver_costos(self.request.user):
                ctx['costos_producto'] = _costos_producto(p)
        return ctx

    def form_valid(self, form):
        respuesta = super().form_valid(form)
        _guardar_limites(self.object, self.request.POST)  # mínimo, reorden y máximo por almacén
        return respuesta


def _dec_o_nada(texto):
    from core.utils import leer_numero
    texto = (texto or '').strip()
    if not texto:
        return None
    try:
        valor = leer_numero(texto)
    except Exception:
        return None
    return valor if valor >= 0 else None


def _guardar_limites(producto, datos):
    from .models import StockAlmacen
    for a in Almacen.objects.filter(activo=True, uso=''):
        claves = (f'alm_{a.pk}_min', f'alm_{a.pk}_reorden', f'alm_{a.pk}_max')
        if not any(k in datos for k in claves):
            continue
        valores = [_dec_o_nada(datos.get(k)) for k in claves]
        s = StockAlmacen.objects.filter(producto=producto, almacen=a).first()
        if s is None and not any(v is not None for v in valores):
            continue
        s = s or StockAlmacen(producto=producto, almacen=a)
        s.stock_minimo, s.punto_reorden, s.stock_maximo = valores
        s.save()


def _almacenes_producto(p):
    """Pestaña Almacenes (INV-15): stock, comprometido y disponible por almacén, ubicación, límites y lotes."""
    from inventario.reportes_masivos import bloqueado, comprometido

    from .models import StockLote
    stocks = {s.almacen_id: s for s in p.stocks.select_related('ubicacion')}
    reservado, retenido = comprometido(), bloqueado()
    lotes = {}
    for sl in StockLote.objects.filter(lote__producto=p, cantidad__gt=0).select_related('lote'):
        lotes.setdefault(sl.almacen_id, []).append(sl)
    filas = []
    for a in Almacen.objects.filter(activo=True).order_by('-es_principal', 'codigo'):
        s = stocks.get(a.pk)
        cantidad = s.cantidad if s else D0
        comp = reservado.get((p.pk, a.pk), D0)
        bloq = retenido.get((p.pk, a.pk), D0)
        if not s and a.uso:
            continue
        filas.append({'a': a, 's': s, 'cantidad': cantidad, 'comprometido': comp, 'bloqueado': bloq,
                      'disponible': cantidad - comp - bloq, 'lotes': lotes.get(a.pk, []),
                      'editable': not a.uso})
    return filas


def _costos_producto(p):
    """Pestaña Costos (INV-14): método, costo promedio, estándar vigente, último costo de compra y la última
    liquidación del costo real."""
    from compras.historial_precios import ultimo_precio
    from produccion.models import CostoEstandar, LiquidacionProducto
    estandar = (CostoEstandar.objects.filter(producto=p, estado='LIBERADO').order_by('-periodo').first()
                or CostoEstandar.objects.filter(producto=p).order_by('-periodo').first())
    compra = ultimo_precio(p)
    liquidacion = (LiquidacionProducto.objects.filter(producto=p).select_related('liquidacion')
                   .order_by('-liquidacion__periodo').first())
    valor = r2(p.stock * p.costo_promedio)
    return {'metodo': 'Promedio ponderado móvil (un costo por empresa para todos los almacenes)',
            'promedio': p.costo_promedio, 'valor': valor, 'estandar': estandar,
            'variacion_estandar': (p.costo_promedio - estandar.unitario) if estandar and estandar.unitario else None,
            'compra': compra, 'puesto': _costo_puesto(p), 'liquidacion': liquidacion}


def _costo_puesto(p):
    """Último costo puesto en almacén (IMP-07): la última compra con gastos vinculados de importación, en unidad de
    almacén = precio de la factura + gastos prorrateados por unidad. None si nunca se importó."""
    from compras.historial_precios import historial
    from compras.models import AjustePrecioCompra
    ajuste = (AjustePrecioCompra.objects.filter(producto=p, importacion__isnull=False)
              .select_related('compra', 'importacion').order_by('-fecha', '-id').first())
    if ajuste is None:
        return None
    gastos = sum((a.diferencia for a in AjustePrecioCompra.objects.filter(
        producto=p, compra=ajuste.compra, importacion__isnull=False)), D0)
    fila = next((f for f in reversed(historial(p)) if f['compra_id'] == ajuste.compra_id), None)
    cantidad = ajuste.cantidad or D0
    if fila is None or not cantidad:
        return None
    factor = p.factor_compra if p.factor_compra and p.factor_compra > 0 else Decimal('1')
    precio = (fila['precio_pen'] / factor).quantize(Decimal('0.0001'))
    return {'precio': precio, 'gasto': (gastos / cantidad).quantize(Decimal('0.0001')),
            'costo': (precio + gastos / cantidad).quantize(Decimal('0.0001')), 'importacion': ajuste.importacion,
            'fecha': ajuste.compra.fecha_emision}


@login_required
def producto_imagen(request, pk):
    p = get_object_or_404(Producto.objects.select_related('imagen'), pk=pk)
    if p.imagen is None:
        raise Http404
    resp = HttpResponse(p.imagen.contenido, content_type=p.imagen.tipo or 'application/octet-stream')
    resp['Cache-Control'] = 'private, max-age=3600'
    resp['X-Content-Type-Options'] = 'nosniff'
    return resp


@login_required
def producto_variantes(request, pk):
    """Genera las variantes (combinaciones de atributos) de un producto plantilla."""
    from . import variantes
    p = get_object_or_404(Producto, pk=pk)
    motivo = variantes.puede_ser_plantilla(p)
    if request.method == 'POST' and not motivo:
        try:
            nuevas = variantes.generar(p, variantes.leer_atributos(request.POST.get('atributos')))
        except variantes.ErrorVariantes as exc:
            messages.error(request, str(exc))
        else:
            if nuevas:
                messages.success(request, f'{len(nuevas)} variantes creadas. Revise el precio y el código de barras '
                                          f'de cada una.')
            else:
                messages.info(request, 'Todas las combinaciones ya existían.')
            return redirect('producto_variantes', pk)
    nombres = {}
    for v in p.variantes.all():
        for k, val in v.atributos.items():
            nombres.setdefault(k, [])
            if val not in nombres[k]:
                nombres[k].append(val)
    sugerido = '\n'.join(f'{k}: {", ".join(vals)}' for k, vals in nombres.items()) or 'Talla: S, M, L\nColor: Negro, Blanco'
    return render(request, 'core/producto_variantes.html', {
        'p': p, 'motivo': motivo, 'variantes': p.variantes.order_by('codigo'), 'sugerido': sugerido,
        'atributos': list(nombres)})


@login_required
def ubigeos_json(request):
    """Departamentos, provincias y distritos para los selectores en cascada (datos INEI)."""
    from . import ubigeo
    resp = JsonResponse(ubigeo.arbol(), safe=False)
    resp['Cache-Control'] = 'private, max-age=86400'
    return resp


class SerieLista(ListaGenerica):
    model = Serie
    titulo = 'Correlativos (series de comprobantes, OC, cotizaciones y vouchers)'
    columnas = [('Tipo', 'get_tipo_display'), ('Serie', 'serie'), ('Último correlativo', 'correlativo'), ('Activo', 'activo')]
    url_nuevo, url_editar = 'serie_nueva', 'serie_editar'


class SerieNueva(FormGenerico, CreateView):
    model, form_class, titulo = Serie, SerieForm, 'Nuevo correlativo'
    success_url = reverse_lazy('series')


class SerieEditar(FormGenerico, UpdateView):
    model, form_class, titulo = Serie, SerieForm, 'Editar correlativo'
    success_url = reverse_lazy('series')
