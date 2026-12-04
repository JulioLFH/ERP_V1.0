"""Ajustes › Empresas del grupo: empresas, creación de empresas y usuarios corporativos."""
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render

from erp import empresas as reg

from . import grupo
from .models import EmpresaGrupo, UsuarioCorporativo


def _exigir_corporativo(request):
    if grupo.corporativo(request) is None:
        raise Http404


@login_required
def empresas(request):
    _exigir_corporativo(request)
    principal = grupo.corporativo(request)
    accion = request.POST.get('accion') if request.method == 'POST' else None
    if accion == 'crear':
        if not grupo.puede_crear(request):
            messages.error(request, 'Su usuario corporativo no crea empresas.')
        else:
            try:
                r = grupo.crear_empresa(request.POST.get('razon_social'), request.POST.get('ruc'), principal,
                                        direccion=request.POST.get('direccion', ''),
                                        ubigeo=request.POST.get('ubigeo', ''),
                                        modelo=request.POST.get('modelo', ''),
                                        copiar=request.POST.getlist('copiar') if request.POST.get('con_copiado')
                                        else None)
                messages.success(request, f'Creando {r.razon_social}: tarda un par de minutos. Esta página se '
                                          f'actualiza sola.')
            except grupo.ErrorGrupo as exc:
                messages.error(request, str(exc))
        return redirect('grupo_panel' if request.POST.get('volver') == 'panel' else 'grupo_empresas')
    if accion == 'reintentar' and grupo.puede_crear(request):
        r = get_object_or_404(EmpresaGrupo.objects.using('default'), pk=request.POST.get('id'),
                              estado__in=['ERROR', 'CREANDO'])
        if r.estado == 'CREANDO' and not grupo.colgada(r):
            messages.info(request, f'{r.razon_social} todavía se está creando.')
            return redirect(request.POST.get('volver') == 'panel' and 'grupo_panel' or 'grupo_empresas')
        grupo.reintentar(r, principal)
        messages.info(request, f'Reintentando la creación de {r.razon_social}.')
        return redirect('grupo_panel' if request.POST.get('volver') == 'panel' else 'grupo_empresas')
    if accion == 'corporativo' and principal.is_superuser:
        User = get_user_model()
        u = get_object_or_404(User.objects.using('default'), pk=request.POST.get('usuario'))
        if request.POST.get('quitar'):
            UsuarioCorporativo.objects.filter(usuario_id=u.pk).delete()
            messages.info(request, f'{u.username} ya no es usuario corporativo.')
        else:
            elegidas = [a for a in request.POST.getlist('empresas') if a in reg.empresas()]
            UsuarioCorporativo.objects.update_or_create(usuario_id=u.pk, defaults={
                'todas': bool(request.POST.get('todas')), 'empresas': elegidas,
                'puede_crear': bool(request.POST.get('puede_crear'))})
            messages.success(request, f'{u.username} es usuario corporativo.')
        return redirect('grupo_empresas')
    registradas = {e.alias: e for e in EmpresaGrupo.objects.using('default')}
    filas = []
    for alias in reg.empresas():
        e = registradas.get(alias)
        filas.append({'alias': alias, 'nombre': reg.razon_social(alias), 'registro': e,
                      'puede_entrar': alias in dict(grupo.empresas_de(request)) and (e is None or e.estado == 'LISTA'),
                      'actual': alias == reg.actual()})
    filas += [{'alias': e.alias, 'nombre': e.razon_social, 'registro': e, 'puede_entrar': False, 'actual': False}
              for e in registradas.values() if e.alias not in reg.empresas()]
    for f in filas:  # creación cortada por un reinicio del servidor: se puede reintentar
        f['colgada'] = grupo.colgada(f['registro'])
    corporativos = []
    if principal.is_superuser:
        User = get_user_model()
        actuales = {c.usuario_id: c for c in UsuarioCorporativo.objects.all()}
        corporativos = [{'u': u, 'c': actuales.get(u.pk)} for u in User.objects.using('default').filter(
            is_active=True).order_by('-is_superuser', 'username')]
    return render(request, 'core/grupo_empresas.html', {
        'filas': filas, 'puede_crear': grupo.puede_crear(request), 'principal': principal,
        'corporativos': corporativos, 'aliases': list(reg.empresas()),
        'empresas_nombres': [(a, reg.razon_social(a)) for a in reg.empresas() if a != 'default'],
        'activas': [f for f in filas if f['alias'] in reg.empresas() and (
            f['registro'] is None or f['registro'].estado == 'LISTA')],
        'copiables': grupo.COPIABLES, 'copia_defecto': grupo.COPIA_POR_DEFECTO,
        'creando': any(f['registro'] and f['registro'].estado == 'CREANDO' for f in filas)})


@login_required
def correo_ceiba(request):
    """REQ-06: correo general de Ceiba (respaldo de las empresas sin correo propio). Solo el administrador de la
    empresa principal."""
    _exigir_corporativo(request)
    principal = grupo.corporativo(request)
    if not principal.is_superuser:
        return render(request, 'core/sin_acceso.html',
                      {'motivo': 'Solo un administrador de la empresa principal configura el correo de Ceiba.'},
                      status=403)
    from django.conf import settings

    from .correo import ErrorCorreo, enviar
    from .forms import CorreoCeibaForm
    from .models import CorreoCeiba
    cfg = CorreoCeiba.actual()
    if request.method == 'POST' and request.POST.get('accion') == 'probar':
        destino = request.POST.get('destino', '').strip() or principal.email
        try:
            enviar([destino], f'Prueba del correo de {settings.ERP_NOMBRE}', 'proveedores/correo_prueba.html',
                   {'usuario': principal}, solo_ceiba=True)
            messages.success(request, f'Correo de prueba enviado a {destino}.')
        except ErrorCorreo as exc:
            messages.error(request, str(exc) if cfg.activa else 'Guarde primero el servidor y el usuario del correo.')
        return redirect('correo_ceiba')
    form = CorreoCeibaForm(request.POST or None, instance=cfg)
    if request.method == 'POST' and form.is_valid():
        form.instance.save(using='default')
        messages.success(request, 'Correo de Ceiba guardado.')
        return redirect('correo_ceiba')
    sin_propio = []
    for alias in reg.empresas():
        token = reg.activar(alias)
        try:
            from .models import CorreoConfig
            propio = CorreoConfig.objects.first()
            if not (propio and propio.activa):
                sin_propio.append(reg.razon_social(alias))
        except Exception:  # base no disponible
            pass
        finally:
            reg.restaurar(token)
    return render(request, 'core/correo_ceiba.html', {'form': form, 'cfg': cfg, 'sin_propio': sin_propio})


def _resumen(alias):
    """Indicadores de una empresa para el panel (sin datos sensibles más allá de totales)."""
    from django.db.models import Max, Sum
    from django.utils import timezone

    from .models import CorreoConfig, Empresa, FacturacionConfig, Serie
    token = reg.activar(alias)
    try:
        from ventas.models import Venta
        hoy = timezone.localdate()
        e = Empresa.objects.first()
        ventas = Venta.objects.filter(periodo=hoy.strftime('%Y%m')).exclude(estado='ANULADO')
        pendientes = []
        if not Serie.objects.filter(activo=True).exists():
            pendientes.append('series')
        correo, facturacion = CorreoConfig.objects.first(), FacturacionConfig.objects.first()  # solo lectura
        if not (correo and correo.activa):
            from .correo import correo_ceiba
            if correo_ceiba() is None:  # REQ-06: con el correo de Ceiba la empresa ya puede enviar
                pendientes.append('correo')
        if not (facturacion and facturacion.activa):
            pendientes.append('facturación electrónica')
        if e and not (e.direccion or '').strip():
            pendientes.append('dirección')
        from .estudio import resumen_contable
        return {'ruc': e.ruc if e else '', 'usuarios': get_user_model().objects.filter(is_active=True).count(),
                'ventas_mes': ventas.aggregate(t=Sum('total_pen'))['t'] or 0,
                'ultima_venta': Venta.objects.aggregate(f=Max('fecha_emision'))['f'], 'pendientes': pendientes,
                'contable': resumen_contable(e.ruc if e else '', bool(e and e.buen_contribuyente)), 'error': ''}
    except Exception as exc:  # base no disponible o en creación
        return {'error': type(exc).__name__}
    finally:
        reg.restaurar(token)


@login_required
def panel(request):
    """Panel del administrador del grupo: todas las empresas, su estado y lo que les falta configurar."""
    _exigir_corporativo(request)
    principal = grupo.corporativo(request)
    if not grupo.ve_panel(request):
        return render(request, 'core/sin_acceso.html',
                      {'motivo': 'Su usuario corporativo no tiene acceso al Panel del grupo.'}, status=403)
    if request.method == 'POST' and request.POST.get('accion') in ('centralizar', 'cerrar', 'ple'):
        return _proceso_masivo(request)
    if request.method == 'POST' and request.POST.get('accion') == 'licencia':
        if not principal.is_superuser:
            messages.error(request, 'Solo el administrador de la empresa principal activa o desactiva módulos del grupo.')
            return redirect('grupo_panel')
        from .modulos import POR_CLAVE
        from .plataforma import FIJOS, guardar_apagados, modulos_del_plan, modulos_permitidos
        from .plataforma import secciones_apagadas
        antes, sec_antes = modulos_permitidos(), set(secciones_apagadas())
        prendidos = set(request.POST.getlist('modulos'))
        # v1.117.7: secciones de cada módulo; las que no vinieron en el formulario conservan su estado
        vistas, marcadas = set(request.POST.getlist('secciones_vistas')), set(request.POST.getlist('secciones'))
        plan = guardar_apagados(modulos_del_plan() - FIJOS - prendidos, principal,
                                secciones=(vistas - marcadas) | (sec_antes - vistas))
        despues, sec_despues = modulos_permitidos(), set(secciones_apagadas())
        from .auditoria import registrar
        registrar('MODIFICAR', plan, {'apagados': [', '.join(sorted(POR_CLAVE[k]['nombre'] for k in antes - despues)),
                                                   ', '.join(sorted(POR_CLAVE[k]['nombre'] for k in despues - antes))],
                                      'secciones_apagadas': [', '.join(sorted(sec_despues - sec_antes)),
                                                             ', '.join(sorted(sec_antes - sec_despues))]},
                  f'Módulos del grupo cambiados por {principal.username}')
        apagados = [POR_CLAVE[k]['nombre'] for k in plan.apagados]
        n_sec = len(plan.secciones_apagadas or [])
        messages.success(request, 'Módulos y secciones del grupo guardados.' + (
            f' Módulos desactivados en todas las empresas: {", ".join(apagados)}.' if apagados
            else ' Todos los módulos del plan activos.') + (
            (f' {n_sec} secciones desactivadas.' if n_sec > 1 else ' 1 sección desactivada.') if n_sec else ''))
        return redirect('grupo_panel')
    if request.method == 'POST' and request.POST.get('accion') == 'nuevo_corporativo':
        if not principal.is_superuser:
            messages.error(request, 'Solo un administrador de la empresa principal crea usuarios corporativos.')
            return redirect('grupo_panel')
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError
        from .modulos import GRUPOS
        from .plataforma import modulos_permitidos
        User = get_user_model()
        usuario = (request.POST.get('usuario') or '').strip()
        clave = request.POST.get('clave') or ''
        admin = bool(request.POST.get('admin'))
        en_plan = modulos_permitidos()
        modulos = [c for c in GRUPOS if c in en_plan] if admin else \
            [c for c in request.POST.getlist('modulos') if c in GRUPOS and c in en_plan]
        empresas_elegidas = [a for a in request.POST.getlist('empresas') if a in reg.empresas()]
        try:
            if not usuario or User.objects.using('default').filter(username__iexact=usuario).exists():
                raise ValidationError('Indique un usuario que no exista.')
            if not modulos:
                raise ValidationError('Elija los módulos que verá (o márquelo como administrador).')
            if not request.POST.get('todas') and not empresas_elegidas:
                raise ValidationError('Elija las empresas que verá (o marque todas).')
            validate_password(clave)
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
            return redirect('grupo_panel')
        token = reg.activar('default')
        try:
            nombres = (request.POST.get('nombre') or '').strip().split(' ', 1)
            u = User.objects.create_user(usuario, (request.POST.get('email') or '').strip(), clave,
                                         first_name=nombres[0], last_name=nombres[1] if len(nombres) > 1 else '')
            from django.contrib.auth.models import Group
            u.groups.set([Group.objects.get_or_create(name=GRUPOS[c])[0] for c in modulos])  # en la principal
            UsuarioCorporativo.objects.create(usuario=u, todas=bool(request.POST.get('todas')),
                                              empresas=empresas_elegidas,
                                              puede_crear=bool(request.POST.get('puede_crear')),
                                              ve_panel=bool(request.POST.get('ve_panel')),
                                              modulos=None if admin else modulos)
            if admin:
                _admin_en_principal(u)
        finally:
            reg.restaurar(token)
        messages.success(request, f'Usuario corporativo {u.username} creado: ingresa en la empresa principal y '
                                  f'pasa a sus empresas desde el menú de usuario. Sus módulos en cada empresa se '
                                  f'ajustan allí, en Ajustes › Usuarios.')
        return redirect('grupo_panel')
    registradas = {e.alias: e for e in EmpresaGrupo.objects.using('default')}
    permitidas = dict(grupo.empresas_de(request))
    tarjetas = []
    for alias in reg.empresas():
        if alias not in permitidas:
            continue
        e = registradas.get(alias)
        listo = e is None or e.estado == 'LISTA'
        resumen = _resumen(alias) if listo else {}
        tarjetas.append({'alias': alias, 'nombre': reg.razon_social(alias), 'registro': e, 'actual': alias == reg.actual(),
                         'listo': listo and not resumen.get('error'),
                         **resumen, 'ruc': resumen.get('ruc') or (e.ruc if e else '')})
    tarjetas += [{'alias': e.alias, 'nombre': e.razon_social, 'registro': e, 'actual': False, 'listo': False,
                  'ruc': e.ruc} for e in registradas.values() if e.alias not in reg.empresas()]
    for t in tarjetas:  # creación cortada por un reinicio del servidor: se puede reintentar
        t['colgada'] = grupo.colgada(t['registro'])
    from . import estado_servicio as es
    from django.conf import settings
    from django.utils import timezone

    from .cronograma_sunat import periodo_anterior
    activas = [t for t in tarjetas if t.get('listo')]
    return render(request, 'core/grupo_panel.html', {
        'tarjetas': tarjetas, 'principal': principal, 'puede_crear': grupo.puede_crear(request),
        'aliases': list(reg.empresas()), 'version': settings.ERP_VERSION,
        'empresas_nombres': [(a, reg.razon_social(a)) for a in reg.empresas() if a != 'default'],
        'modulos_elegibles': _modulos_elegibles(), 'disp_30': es.disponibilidad(30),
        'activas': activas, 'periodo_masivo': periodo_anterior(timezone.localdate()),
        'copiables': grupo.COPIABLES, 'copia_defecto': grupo.COPIA_POR_DEFECTO, **_plan_para_panel(),
        'creando': any(t['registro'] and t['registro'].estado == 'CREANDO' for t in tarjetas)})


def _admin_en_principal(u):
    """Corporativo administrador (sin ser superusuario de la principal): allí tiene todas las acciones de sus módulos,
    también las sensibles. Se sigue editando como cualquier corporativo."""
    from .models import PerfilUsuario
    from .permisos import TODAS
    perfil, _ = PerfilUsuario.objects.using('default').get_or_create(usuario=u)
    perfil.acciones = sorted(TODAS)
    perfil.save(using='default')


def _modulos_elegibles():
    """[(clave, nombre)] de los módulos del plan que se pueden dar a un usuario corporativo nuevo."""
    from .modulos import GRUPOS, POR_CLAVE
    from .plataforma import modulos_permitidos
    en_plan = modulos_permitidos()
    return [(c, POR_CLAVE[c]['nombre']) for c in GRUPOS if c in en_plan]


def _plan_para_panel():
    """REQ-03: el plan del grupo (solo lectura para el cliente; lo cambia la plataforma Ceiba)."""
    from .modulos import MODULOS
    from .plataforma import FIJOS, modulos_del_plan, modulos_permitidos, plan_actual
    plan, del_plan, activos = plan_actual(), modulos_del_plan(), modulos_permitidos()
    licencia = _licencia(del_plan, activos)
    return {'plan_grupo': plan.nombre if plan else 'Completo', 'plan_todos': plan is None or plan.todos,
            'plan_modulos': [m['nombre'] for m in MODULOS if m['clave'] in del_plan and m['clave'] not in FIJOS],
            'plan_fuera': [m['nombre'] for m in MODULOS if m['clave'] not in del_plan],
            # licencia del grupo: los del plan que el administrador deja activos o apaga para todas las empresas
            'licencia': licencia,
            'plan_apagados': [m['nombre'] for m in MODULOS if m['clave'] in del_plan - activos],
            'secciones_off': sum(m['n_total'] - m['n_activas'] for m in licencia if m['activo'])}


def _licencia(del_plan, activos):
    """Módulos del plan (salvo los fijos) con sus secciones del menú y si están activas en el grupo (v1.117.7)."""
    from .modulos import MODULOS
    from .plataforma import FIJOS, secciones_apagadas, secciones_de_modulo
    apagadas = secciones_apagadas()
    mods = [m for m in MODULOS if m['clave'] in del_plan and m['clave'] not in FIJOS]
    secciones = {m['clave']: secciones_de_modulo(m) for m in mods}
    donde = {}  # pantalla -> módulos donde aparece (Clientes / Proveedores son la misma pantalla)
    for m in mods:
        for _, _, ps in secciones[m['clave']]:
            for c, _ in ps:
                donde.setdefault(c, []).append(m['nombre'])
    salida = []
    for m in mods:
        secs = [{'titulo': t, 'grupo': g, 'pantallas': [
            {'clave': c, 'etiqueta': e, 'activa': c not in apagadas,
             'otros': ', '.join(n for n in donde[c] if n != m['nombre'])} for c, e in ps]}
            for t, g, ps in secciones[m['clave']]]
        claves = [p for s in secs for p in s['pantallas']]
        salida.append({'clave': m['clave'], 'nombre': m['nombre'], 'icono': m.get('icono', 'bi-grid'),
                       'color': m.get('color', '#495057'), 'descripcion': m.get('descripcion', ''),
                       'activo': m['clave'] in activos, 'secciones': secs, 'n_total': len(claves),
                       'n_activas': sum(1 for p in claves if p['activa'])})
    return salida


def _proceso_masivo(request):
    """Centralizar, cerrar el periodo o descargar los PLE de varias empresas a la vez (las que el usuario puede
    abrir). Cerrar exige ser administrador en la empresa principal."""
    from django.http import HttpResponse

    from . import estudio
    principal = grupo.corporativo(request)
    accion = request.POST.get('accion')
    periodo = (request.POST.get('periodo') or '').replace('-', '')[:6]
    permitidas = dict(grupo.empresas_de(request))
    elegidas = [a for a in request.POST.getlist('empresas') if a in permitidas]
    if not (len(periodo) == 6 and periodo.isdigit()) or not elegidas:
        messages.error(request, 'Elija el periodo y al menos una empresa.')
        return redirect('grupo_panel')
    if accion == 'cerrar' and not principal.is_superuser:
        messages.error(request, 'Solo un administrador de la empresa principal cierra periodos de varias empresas.')
        return redirect('grupo_panel')
    if accion == 'ple':
        datos, _ = estudio.ple_zip(elegidas, periodo)
        resp = HttpResponse(datos, content_type='application/zip')
        resp['Content-Disposition'] = f'attachment; filename="PLE_{periodo}_{len(elegidas)}_empresas.zip"'
        return resp
    for alias, ok, texto in estudio.ejecutar(elegidas, accion, periodo):
        (messages.success if ok else messages.error)(request, f'{permitidas.get(alias, alias)}: {texto}.')
    return redirect('grupo_panel')


@login_required
def entrar(request):
    if request.method != 'POST':
        return redirect('grupo_empresas')
    try:
        grupo.entrar(request, request.POST.get('empresa', ''))
        messages.success(request, f'Ahora trabaja en {reg.razon_social(request.session["empresa"])}.')
        return redirect('home')
    except grupo.ErrorGrupo as exc:
        messages.error(request, str(exc))
        return redirect(request.META.get('HTTP_REFERER') or 'home')


@login_required
def estado(request):
    _exigir_corporativo(request)
    return JsonResponse({e.alias: {'estado': e.estado, 'mensaje': e.mensaje}
                         for e in EmpresaGrupo.objects.using('default')})


@login_required
def corporativo_editar(request, pk):
    """Editar un usuario corporativo: datos, contraseña, empresas que ve, módulos y si crea empresas. Los módulos se
    aplican en la principal y son con los que entra por primera vez a otra empresa; en las empresas donde ya entró se
    ajustan allí (Ajustes › Usuarios), como siempre."""
    from django.contrib.auth.models import Group
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError

    from .modulos import GRUPOS, POR_CLAVE, modulos_del_usuario
    from .plataforma import modulos_permitidos
    _exigir_corporativo(request)
    principal = grupo.corporativo(request)
    if not principal.is_superuser:
        return render(request, 'core/sin_acceso.html',
                      {'motivo': 'Solo un administrador de la empresa principal edita usuarios corporativos.'},
                      status=403)
    User = get_user_model()
    admin_principal = User.objects.using('default').filter(pk=pk, is_superuser=True, is_active=True).first()
    if admin_principal is not None:
        # v1.117.59: un administrador de la principal no tiene módulos ni empresas que elegir (ve todo): su ficha
        # (datos, contraseña, rol) se edita en Ajustes › Usuarios de la principal. Desde otra empresa se pasa antes
        # a la principal, porque allí el mismo usuario tiene otro número.
        if reg.actual() != 'default':
            try:
                grupo.entrar(request, 'default')
            except grupo.ErrorGrupo as exc:
                messages.error(request, str(exc))
                return redirect('grupo_empresas')
            messages.info(request, f'Ahora trabaja en {reg.razon_social("default")}: allí se edita '
                                   f'{admin_principal.username}.')
        return redirect('usuario_editar', admin_principal.pk)
    token = reg.activar('default')  # el usuario corporativo y su registro viven en la base principal
    try:
        u = get_object_or_404(User.objects.using('default'), pk=pk, is_superuser=False)
        c = get_object_or_404(UsuarioCorporativo.objects.using('default'), usuario_id=u.pk)
        en_plan = modulos_permitidos()
        elegibles = [(k, POR_CLAVE[k]['nombre']) for k in GRUPOS if k in en_plan]
        actuales_principal = [k for k in GRUPOS if k in en_plan and GRUPOS[k] in
                              set(u.groups.values_list('name', flat=True))]
        error = ''
        if request.method == 'POST':
            admin = bool(request.POST.get('admin'))
            modulos = [k for k, _ in elegibles] if admin else \
                [k for k in request.POST.getlist('modulos') if k in GRUPOS and k in en_plan]
            todas = bool(request.POST.get('todas'))
            empresas_elegidas = [a for a in request.POST.getlist('empresas') if a in reg.empresas() and a != 'default']
            clave = request.POST.get('clave') or ''
            try:
                if not modulos:
                    raise ValidationError('Elija los módulos que verá (o márquelo como administrador).')
                if not todas and not empresas_elegidas:
                    raise ValidationError('Elija las empresas que verá (o marque todas).')
                if clave:
                    if clave != (request.POST.get('clave2') or ''):
                        raise ValidationError('Las contraseñas no coinciden.')
                    validate_password(clave, u)
            except ValidationError as exc:
                error = ' '.join(exc.messages)
            if not error:
                nombres = (request.POST.get('nombre') or '').strip().split(' ', 1)
                u.first_name, u.last_name = nombres[0], nombres[1] if len(nombres) > 1 else ''
                u.email = (request.POST.get('email') or '').strip()
                u.is_active = bool(request.POST.get('activo'))
                if clave:
                    u.set_password(clave)
                u.save(using='default')
                # en la principal: los módulos elegidos (conserva grupos ajenos a los módulos del plan)
                otros = u.groups.exclude(name__in=[GRUPOS[k] for k, _ in elegibles])
                u.groups.set(list(otros) + [Group.objects.get_or_create(name=GRUPOS[k])[0] for k in modulos])
                c.todas, c.empresas = todas, empresas_elegidas
                c.puede_crear = bool(request.POST.get('puede_crear'))
                c.ve_panel = bool(request.POST.get('ve_panel'))
                c.modulos = None if admin else modulos
                c.save(using='default')
                if admin:
                    _admin_en_principal(u)
                from .auditoria import registrar
                registrar('MODIFICAR', u, {'empresas': ['', 'todas' if todas else ', '.join(empresas_elegidas)],
                                           'modulos': [', '.join(actuales_principal),
                                                       'administrador' if admin else ', '.join(modulos)]},
                          f'Usuario corporativo {u.username} editado por {principal.username}')
                messages.success(request, f'Usuario corporativo {u.username} guardado.')
                return redirect('grupo_empresas')
    finally:
        reg.restaurar(token)
    # lo que tiene hoy en cada empresa (solo lectura: allí se ajusta en Ajustes › Usuarios)
    por_empresa = []
    from .modulos import _ocultos_empresa
    for alias in reg.empresas():
        t = reg.activar(alias)
        try:
            local = User.objects.filter(username=u.username).first()
            fila = {'nombre': reg.razon_social(alias), 'principal': alias == 'default', 'local': local,
                    've': alias == 'default' or c.todas or alias in (c.empresas or [])}
            if local is not None:
                fila['admin'] = local.is_superuser
                fila['activo'] = local.is_active
                fila['modulos'] = sorted(POR_CLAVE[k]['nombre'] for k in modulos_del_usuario(local) if k in GRUPOS)
                # módulos que tiene asignados pero la empresa oculta (Ajustes › Giro y régimen): no los ve
                asignados = set(POR_CLAVE) if local.is_superuser else {
                    k for k, n in GRUPOS.items() if n in set(local.groups.values_list('name', flat=True))}
                fila['ocultos'] = sorted(POR_CLAVE[k]['nombre'] for k in asignados & _ocultos_empresa()
                                         if k in GRUPOS)
        except Exception:  # base no disponible
            fila = {'nombre': reg.razon_social(alias), 've': False, 'local': None, 'error': True}
        finally:
            reg.restaurar(t)
        por_empresa.append(fila)
    datos = request.POST if request.method == 'POST' else None
    return render(request, 'core/grupo_corporativo.html', {
        'u': u, 'c': c, 'elegibles': elegibles, 'error': error, 'por_empresa': por_empresa,
        'empresas_nombres': [(a, reg.razon_social(a)) for a in reg.empresas() if a != 'default'],
        'marcados': datos.getlist('modulos') if datos else actuales_principal,
        'es_admin': bool(datos.get('admin')) if datos else c.modulos is None,
        'todas': bool(datos.get('todas')) if datos else c.todas,
        'empresas_marcadas': datos.getlist('empresas') if datos else (c.empresas or []),
        'puede_crear': bool(datos.get('puede_crear')) if datos else c.puede_crear,
        've_panel': bool(datos.get('ve_panel')) if datos else c.ve_panel,
        'nombre': datos.get('nombre') if datos else u.get_full_name(),
        'email': datos.get('email') if datos else u.email,
        'activo': bool(datos.get('activo')) if datos else u.is_active})
