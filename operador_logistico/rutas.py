"""v1.117.15: rutas de recojo en Lima y Callao.

La sugerencia toma las solicitudes de recojo pendientes del día (Asignado, sin ruta, con fecha pedida hasta ese día o
sin fecha). v1.117.25: primero por operador (la solicitud que ya tiene operador va a su ruta) y luego por
cercanía (cada parada al operador que vive más cerca, de la más cercana a la más lejana, sin pasar la capacidad de
la unidad: kg, bultos o paradas); lo que sobra se agrupa por zona (Norte, Centro, Este, Sur, Callao), sin operador. v1.117.16: la ruta se programa desde la dirección
del operador: cada ruta va al operador libre que vive más cerca y sus paradas se ordenan por cercanía saliendo de su
casa (vecino más cercano); el recorrido termina en la base de Go, donde la carga se entrega a la agencia o al transportista (no hay almacén). Sin operadores
con dirección, la ruta sale de la base de Go. Logística la ajusta a mano y el operador la ve en el celular con el
botón de Google Maps.

Dónde está cada almacén, sin servicios de mapas pagados:
1. las coordenadas de la ficha logística del cliente (se aprenden solas en el primer recojo con el GPS del celular);
2. el GPS de un recojo anterior del mismo cliente;
3. el centro aproximado del distrito (ubigeo del almacén): alcanza para la zona y un orden aproximado."""
import math
from decimal import Decimal
from urllib.parse import quote

from django.db import transaction
from django.db.models import Max, Sum
from django.utils import timezone

from .models import ClienteLogistico, ConfigOperador, OperadorRecojo, SolicitudRecojo, RutaRecojo


class ErrorRuta(Exception):
    pass


# ubigeo -> (distrito, zona, latitud, longitud aproximadas del centro del distrito)
DISTRITOS = {
    '150101': ('Lima', 'Centro', -12.0464, -77.0428), '150102': ('Ancón', 'Norte', -11.7739, -77.1764),
    '150103': ('Ate', 'Este', -12.0257, -76.9200), '150104': ('Barranco', 'Sur', -12.1494, -77.0216),
    '150105': ('Breña', 'Centro', -12.0597, -77.0503), '150106': ('Carabayllo', 'Norte', -11.8900, -77.0300),
    '150107': ('Chaclacayo', 'Este', -11.9750, -76.7700), '150108': ('Chorrillos', 'Sur', -12.1700, -77.0150),
    '150109': ('Cieneguilla', 'Este', -12.0700, -76.7800), '150110': ('Comas', 'Norte', -11.9400, -77.0600),
    '150111': ('El Agustino', 'Este', -12.0450, -76.9950), '150112': ('Independencia', 'Norte', -11.9900, -77.0500),
    '150113': ('Jesús María', 'Centro', -12.0750, -77.0450), '150114': ('La Molina', 'Este', -12.0800, -76.9300),
    '150115': ('La Victoria', 'Centro', -12.0700, -77.0200), '150116': ('Lince', 'Centro', -12.0850, -77.0350),
    '150117': ('Los Olivos', 'Norte', -11.9700, -77.0700), '150118': ('Lurigancho', 'Este', -11.9800, -76.8500),
    '150119': ('Lurín', 'Sur', -12.2750, -76.8700), '150120': ('Magdalena del Mar', 'Centro', -12.0910, -77.0700),
    '150121': ('Pueblo Libre', 'Centro', -12.0750, -77.0650), '150122': ('Miraflores', 'Centro', -12.1200, -77.0300),
    '150123': ('Pachacámac', 'Sur', -12.2300, -76.8600), '150124': ('Pucusana', 'Sur', -12.4800, -76.8000),
    '150125': ('Puente Piedra', 'Norte', -11.8650, -77.0750), '150126': ('Punta Hermosa', 'Sur', -12.3350, -76.8250),
    '150127': ('Punta Negra', 'Sur', -12.3650, -76.7950), '150128': ('Rímac', 'Centro', -12.0300, -77.0300),
    '150129': ('San Bartolo', 'Sur', -12.3900, -76.7800), '150130': ('San Borja', 'Centro', -12.1000, -76.9950),
    '150131': ('San Isidro', 'Centro', -12.0970, -77.0360),
    '150132': ('San Juan de Lurigancho', 'Este', -11.9800, -77.0000),
    '150133': ('San Juan de Miraflores', 'Sur', -12.1600, -76.9700), '150134': ('San Luis', 'Este', -12.0750, -76.9950),
    '150135': ('San Martín de Porres', 'Norte', -12.0000, -77.0850),
    '150136': ('San Miguel', 'Centro', -12.0770, -77.0900), '150137': ('Santa Anita', 'Este', -12.0450, -76.9700),
    '150138': ('Santa María del Mar', 'Sur', -12.4100, -76.7750), '150139': ('Santa Rosa', 'Norte', -11.8000, -77.1650),
    '150140': ('Santiago de Surco', 'Sur', -12.1400, -76.9900), '150141': ('Surquillo', 'Centro', -12.1150, -77.0150),
    '150142': ('Villa El Salvador', 'Sur', -12.2150, -76.9400),
    '150143': ('Villa María del Triunfo', 'Sur', -12.1650, -76.9350),
    '070101': ('Callao', 'Callao', -12.0500, -77.1200), '070102': ('Bellavista', 'Callao', -12.0600, -77.1050),
    '070103': ('Carmen de la Legua', 'Callao', -12.0450, -77.0950), '070104': ('La Perla', 'Callao', -12.0700, -77.1150),
    '070105': ('La Punta', 'Callao', -12.0720, -77.1630), '070106': ('Ventanilla', 'Callao', -11.8750, -77.1300),
    '070107': ('Mi Perú', 'Callao', -11.8550, -77.1250),
}
ZONAS = ['Norte', 'Callao', 'Centro', 'Este', 'Sur']
SIN_ZONA = 'Fuera de Lima o sin distrito'
MAX_GOOGLE = 10  # paradas que Google Maps abre en un solo recorrido (origen + 9 puntos intermedios + destino)


def distancia_km(a, b):
    """Distancia en línea recta (haversine) entre dos (latitud, longitud)."""
    lat1, lon1, lat2, lon2 = (math.radians(float(x)) for x in (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def distrito(ubigeo):
    fila = DISTRITOS.get((ubigeo or '').strip())
    return fila[0] if fila else ''


def zona_de(ubigeo):
    fila = DISTRITOS.get((ubigeo or '').strip())
    return fila[1] if fila else SIN_ZONA


def base():
    """(latitud, longitud) de la base de Go o None."""
    cfg = ConfigOperador.actual()
    if cfg.base_latitud is not None and cfg.base_longitud is not None:
        return (cfg.base_latitud, cfg.base_longitud)
    return None


def salida(ficha):
    """De dónde sale el operador según su ficha: {'lat', 'lon', 'fuente', 'texto'} o None. Con coordenadas, el punto
    exacto; con solo el distrito, su centro (alcanza para elegir la zona y el orden)."""
    if ficha is None:
        return None
    fila = DISTRITOS.get((ficha.ubigeo or '').strip())
    texto = ', '.join(x for x in (ficha.direccion, fila[0] if fila else '') if x)
    if ficha.latitud is not None and ficha.longitud is not None:
        return {'lat': ficha.latitud, 'lon': ficha.longitud, 'fuente': 'operador', 'texto': texto}
    if fila:
        return {'lat': Decimal(str(fila[2])), 'lon': Decimal(str(fila[3])), 'fuente': 'operador (distrito)',
                'texto': texto}
    return None


def salida_de(usuario):
    if usuario is None:
        return None
    return salida(OperadorRecojo.objects.filter(usuario=usuario).first())


def origen(ruta):
    """Punto de partida de la ruta: la casa del operador asignado o, si no tiene dirección, la base de Go."""
    o = salida_de(ruta.operador) if ruta.operador_id else None
    if o:
        return o
    b = base()
    if b:
        return {'lat': b[0], 'lon': b[1], 'fuente': 'go',
                'texto': ConfigOperador.actual().base_direccion or 'Almacén de Go'}
    return None


def _xy(o):
    return (o['lat'], o['lon']) if o else None


def operadores():
    """Usuarios activos que pueden recoger (la app del celular)."""
    from django.contrib.auth import get_user_model
    from core.permisos import puede
    return [u for u in get_user_model().objects.filter(is_active=True).order_by('first_name', 'username')
            if puede(u, 'operador_logistico.operar')]


def operadores_libres(fecha):
    """Operadores que salen ese día, con dirección y sin otra ruta abierta: [(ficha, salida)]."""
    ocupados = set(RutaRecojo.objects.filter(fecha=fecha, operador__isnull=False)
                   .exclude(estado='CERRADA').values_list('operador_id', flat=True))
    validos = {u.pk for u in operadores()}
    libres = []
    for f in OperadorRecojo.objects.filter(activo=True, usuario__is_active=True).select_related('usuario'):
        o = salida(f)
        if o and f.usuario_id in validos and f.usuario_id not in ocupados:
            libres.append((f, o))
    return libres


def _centro(items):
    con = [i for i in items if i['lat'] is not None]
    if not con:
        return None
    return (sum(float(i['lat']) for i in con) / len(con), sum(float(i['lon']) for i in con) / len(con))


def punto(sol, perfil=None):
    """(latitud, longitud, fuente) del almacén de la solicitud, o (None, None, '')."""
    perfil = perfil if perfil is not None else ClienteLogistico.objects.filter(tercero_id=sol.cliente_id).first()
    if perfil and perfil.almacen_latitud is not None and perfil.almacen_longitud is not None:
        return perfil.almacen_latitud, perfil.almacen_longitud, 'ficha'
    anterior = SolicitudRecojo.objects.filter(cliente_id=sol.cliente_id, latitud__isnull=False,
                                              longitud__isnull=False).order_by('-atendida_en', '-pk').first()
    if anterior is not None:
        return anterior.latitud, anterior.longitud, 'recojo anterior'
    fila = DISTRITOS.get((sol.almacen_ubigeo or (perfil.almacen_ubigeo if perfil else '') or '').strip())
    if fila:
        return Decimal(str(fila[2])), Decimal(str(fila[3])), 'distrito'
    return None, None, ''


def carga(sol):
    """(bultos, kg) de la solicitud: sus guías (del XML) o los bultos que indicó el cliente."""
    t = sol.guias.aggregate(b=Sum('bultos'), k=Sum('peso'))
    bultos = t['b'] or sol.bultos or 0
    return int(bultos), t['k'] or Decimal('0')


def detalle(sol, perfil=None):
    """Lo que la pantalla y la hoja muestran de cada parada."""
    lat, lon, fuente = punto(sol, perfil)
    bultos, kg = carga(sol)
    ubigeo = sol.almacen_ubigeo or (perfil.almacen_ubigeo if perfil else '')
    return {'sol': sol, 'lat': lat, 'lon': lon, 'fuente': fuente, 'bultos': bultos, 'kg': kg,
            'distrito': distrito(ubigeo), 'zona': zona_de(ubigeo),
            'guias': list(sol.guias.select_related('estado', 'operador_destino', 'consolidado__transportista',
                                                    'consolidado__sede_embarque__agencia__tercero')
                          .order_by('serie', 'numero'))}


def _ordenar(items, desde):
    """Vecino más cercano desde el punto de partida (o desde la parada más al norte). Las paradas sin ubicación van al
    final, en el orden en que llegaron."""
    con = [i for i in items if i['lat'] is not None]
    sin = [i for i in items if i['lat'] is None]
    if not con:
        return sin
    actual = desde or (max(con, key=lambda i: i['lat'])['lat'], max(con, key=lambda i: i['lat'])['lon'])
    orden = []
    while con:
        cerca = min(con, key=lambda i: distancia_km(actual, (i['lat'], i['lon'])))
        con.remove(cerca)
        orden.append(cerca)
        actual = (cerca['lat'], cerca['lon'])
    return orden + sin


def _partir(items, cfg):
    """Corta la lista ordenada en rutas que respetan la capacidad de la unidad."""
    tramos, actual, kg, bultos = [], [], Decimal('0'), 0
    for i in items:
        pasa = actual and (
            (cfg.capacidad_kg and kg + i['kg'] > cfg.capacidad_kg) or
            (cfg.capacidad_bultos and bultos + i['bultos'] > cfg.capacidad_bultos) or
            (cfg.max_paradas and len(actual) >= cfg.max_paradas))
        if pasa:
            tramos.append(actual)
            actual, kg, bultos = [], Decimal('0'), 0
        actual.append(i)
        kg += i['kg']
        bultos += i['bultos']
    if actual:
        tramos.append(actual)
    return tramos


def pendientes(fecha):
    """Solicitudes por recoger ese día que aún no están en una ruta (v1.117.31: sin las observadas)."""
    from django.db.models import Q
    return SolicitudRecojo.objects.filter(estado='ASIGNADO', ruta__isnull=True, observaciones='') \
        .filter(Q(fecha_recojo__isnull=True) | Q(fecha_recojo__lte=fecha)).select_related('cliente').order_by('creado')


def de_otros_dias(fecha):
    """v1.117.32: las solicitudes sin ruta que el cliente pidió para un día posterior (no salen en la ruta de este día;
    la pantalla las avisa con el enlace a su fecha)."""
    return SolicitudRecojo.objects.filter(estado='ASIGNADO', ruta__isnull=True, observaciones='',
                                          fecha_recojo__gt=fecha).select_related('cliente').order_by('fecha_recojo',
                                                                                                     'creado')


def observadas():
    """v1.117.32: solicitudes por recoger que quedaron Observadas (no salen a ruta hasta levantar la observación)."""
    return SolicitudRecojo.objects.filter(estado='ASIGNADO').exclude(observaciones='')


def _cabe(tramo, i, cfg):
    """¿La parada entra en la ruta sin pasar la capacidad de la unidad (kg, bultos, paradas)?"""
    if not tramo:
        return True
    kg = sum((x['kg'] for x in tramo), Decimal('0')) + i['kg']
    bultos = sum(x['bultos'] for x in tramo) + i['bultos']
    return not ((cfg.capacidad_kg and kg > cfg.capacidad_kg) or
                (cfg.capacidad_bultos and bultos > cfg.capacidad_bultos) or
                (cfg.max_paradas and len(tramo) + 1 > cfg.max_paradas))


def _nombre_operador(u):
    return ((u.get_full_name() or u.username) if u is not None else 'Sin operador')[:60]


@transaction.atomic
def sugerir(fecha, usuario=None, rehacer=False):
    """Arma las rutas sugeridas del día con lo pendiente. v1.117.25: primero por operador y luego por cercanía:
    1. la solicitud que ya tiene operador va a la ruta de ese operador;
    2. las demás van al operador que vive más cerca, empezando por la parada más cercana a alguno de ellos y así
       hasta la más lejana, sin pasar la capacidad de la unidad;
    3. lo que sobra (sin operadores con dirección, sin capacidad o sin ubicación) se agrupa por zona, sin operador.
    Cada ruta de operador sale de su casa y ordena sus paradas por cercanía. Si el operador ya tiene una ruta del día
    en «Armando», se le agregan ahí. rehacer: deshace antes las rutas del día que siguen en «Armando» (las que ya
    salieron no se tocan). Devuelve las rutas creadas o cambiadas."""
    if rehacer:
        for r in RutaRecojo.objects.filter(fecha=fecha, estado='ARMANDO'):
            eliminar(r)
    cfg = ConfigOperador.actual()
    perfiles = {p.tercero_id: p for p in ClienteLogistico.objects.all()}
    items = [detalle(sol, perfiles.get(sol.cliente_id)) for sol in pendientes(fecha).select_related('operador')]
    validos = {u.pk: u for u in operadores()}
    en_curso = set(RutaRecojo.objects.filter(fecha=fecha, operador__isnull=False).exclude(estado='ARMANDO')
                   .values_list('operador_id', flat=True))
    fichas = {f.usuario_id: f for f in OperadorRecojo.objects.filter(usuario_id__in=validos).select_related('usuario')}
    # 1. amarrar por operador: la solicitud que ya tiene su operador
    por_operador, libres = {}, []
    for i in items:
        op = i['sol'].operador_id
        if op in validos and op not in en_curso:
            por_operador.setdefault(op, []).append(i)
        else:
            libres.append(i)
    # 2. por cercanía: cada parada al operador más cercano que aún tenga capacidad, de la más cercana a la más lejana
    casas = {uid: salida(f) for uid, f in fichas.items()
             if f.activo and uid not in en_curso and salida(f) is not None}
    sobran = []
    con_lugar = [i for i in libres if i['lat'] is not None]
    sin_lugar = [i for i in libres if i['lat'] is None]
    while con_lugar and casas:
        pares = sorted((distancia_km((i['lat'], i['lon']), _xy(o)), n, uid) for n, i in enumerate(con_lugar)
                       for uid, o in casas.items() if _cabe(por_operador.get(uid, []), i, cfg))
        if not pares:
            break
        _, n, uid = pares[0]
        por_operador.setdefault(uid, []).append(con_lugar.pop(n))
    sobran = con_lugar + sin_lugar
    # rutas de cada operador (si se pasa de la capacidad con lo que ya tenía asignado, abre otra ruta suya)
    creadas = []
    for uid, paradas in por_operador.items():
        u = validos[uid]
        ficha = fichas.get(uid)
        sale = salida(ficha) if ficha else None
        existente = RutaRecojo.objects.filter(fecha=fecha, operador_id=uid, estado='ARMANDO').order_by('pk').first()
        orden = _ordenar(paradas, _xy(sale) or base())
        tramos = _partir(orden, cfg)
        for n, tramo in enumerate(tramos):
            if n == 0 and existente is not None:
                ruta = existente
            else:
                nombre = _nombre_operador(u) if len(tramos) == 1 and existente is None else \
                    f'{_nombre_operador(u)[:55]} {n + 1 if existente is None else n + 1}'
                ruta = RutaRecojo.objects.create(fecha=fecha, zona=nombre, sugerida=True, operador=u,
                                                 placa=((ficha.placa if ficha else '') or '').upper()[:15],
                                                 creado_por=usuario if _es_usuario(usuario) else None)
            base_orden = ruta.paradas.aggregate(m=Max('orden_ruta'))['m'] or 0
            for k, i in enumerate(tramo, 1):
                SolicitudRecojo.objects.filter(pk=i['sol'].pk).update(ruta=ruta, orden_ruta=base_orden + k, operador=u)
            if ruta == existente:
                ordenar_por_cercania(ruta)
            creadas.append(ruta)
    # 3. lo que sobra, por zona y sin operador
    por_zona = {}
    for i in sobran:
        por_zona.setdefault(i['zona'], []).append(i)
    for zona in ZONAS + [SIN_ZONA]:
        if not por_zona.get(zona):
            continue
        tramos = _partir(_ordenar(por_zona[zona], base()), cfg)
        for n, tramo in enumerate(tramos, 1):
            ruta = RutaRecojo.objects.create(fecha=fecha, zona=zona if len(tramos) == 1 else f'{zona} {n}',
                                             sugerida=True, creado_por=usuario if _es_usuario(usuario) else None)
            for orden, i in enumerate(tramo, 1):
                SolicitudRecojo.objects.filter(pk=i['sol'].pk).update(ruta=ruta, orden_ruta=orden)
            creadas.append(ruta)
    return creadas


def _es_usuario(usuario):
    return usuario is not None and getattr(usuario, 'is_authenticated', False)


def _editable(ruta):
    if ruta.estado == 'CERRADA':
        raise ErrorRuta(f'La ruta {ruta.numero} ya está cerrada.')


def nueva(fecha, usuario=None, zona='Manual'):
    return RutaRecojo.objects.create(fecha=fecha, zona=zona, creado_por=usuario if _es_usuario(usuario) else None)


def agregar(sol, ruta):
    """Pone la solicitud al final de la ruta (o la pasa de otra ruta a esta)."""
    _editable(ruta)
    if sol.estado != 'ASIGNADO':
        raise ErrorRuta(f'La solicitud {sol.numero} ya no está por recoger.')
    if sol.observada:  # v1.117.31: el pedido no cumple el formato: primero se revisa
        raise ErrorRuta(f'La solicitud {sol.numero} está observada: revise sus observaciones y levántelas antes de '
                        f'ponerla en una ruta.')
    anterior = sol.ruta
    sol.ruta = ruta
    sol.orden_ruta = (ruta.paradas.exclude(pk=sol.pk).aggregate(m=Max('orden_ruta'))['m'] or 0) + 1
    if ruta.operador_id:
        sol.operador_id = ruta.operador_id
    sol.save(update_fields=['ruta', 'orden_ruta', 'operador'])
    if anterior is not None and anterior.pk != ruta.pk:
        renumerar(anterior)


def quitar(sol):
    """La saca de su ruta: vuelve a «sin ruta» para otra ruta u otro día."""
    ruta = sol.ruta
    if ruta is None:
        return
    _editable(ruta)
    sol.ruta, sol.orden_ruta = None, 0
    sol.save(update_fields=['ruta', 'orden_ruta'])
    renumerar(ruta)


def renumerar(ruta):
    for n, s in enumerate(ruta.paradas.order_by('orden_ruta', 'pk'), 1):
        if s.orden_ruta != n:
            SolicitudRecojo.objects.filter(pk=s.pk).update(orden_ruta=n)


def mover(sol, paso):
    """Sube (-1) o baja (+1) la parada un lugar dentro de su ruta."""
    ruta = sol.ruta
    if ruta is None:
        return
    _editable(ruta)
    renumerar(ruta)
    paradas = list(ruta.paradas.order_by('orden_ruta', 'pk'))
    i = next(n for n, s in enumerate(paradas) if s.pk == sol.pk)
    j = i + paso
    if 0 <= j < len(paradas):
        paradas[i], paradas[j] = paradas[j], paradas[i]
        for n, s in enumerate(paradas, 1):
            SolicitudRecojo.objects.filter(pk=s.pk).update(orden_ruta=n)


def ordenar_por_cercania(ruta):
    """Vuelve a ordenar las paradas pendientes por cercanía saliendo de la casa del operador (o de la base de Go); las
    ya recogidas quedan primero y el orden sigue desde la última."""
    _editable(ruta)
    perfiles = {p.tercero_id: p for p in ClienteLogistico.objects.all()}
    hechas = list(ruta.paradas.exclude(estado='ASIGNADO').order_by('orden_ruta', 'pk'))
    items = [detalle(s, perfiles.get(s.cliente_id)) for s in ruta.paradas.filter(estado='ASIGNADO')]
    desde = _xy(origen(ruta))
    if hechas and hechas[-1].latitud is not None:
        desde = (hechas[-1].latitud, hechas[-1].longitud)
    for n, s in enumerate(hechas + [i['sol'] for i in _ordenar(items, desde)], 1):
        SolicitudRecojo.objects.filter(pk=s.pk).update(orden_ruta=n)


@transaction.atomic
def conductor_de(operador):
    """v1.117.41: el conductor registrado en Logística que es ese usuario (por su trabajador), si lo hay."""
    if operador is None:
        return None
    from logistica.models import Conductor
    return Conductor.objects.filter(activo=True, trabajador__usuario=operador).first()


@transaction.atomic
def asignar(ruta, operador=None, placa='', conductor=None, fecha=None, usuario=None):
    """Operador, fecha, placa y conductor de la ruta; sus paradas quedan asignadas a ese operador (lo ve en el
    celular). Si cambia el operador y tiene dirección, las paradas pendientes se reordenan saliendo de su casa. Sin
    placa, la habitual; sin conductor, el del operador. v1.117.41: la placa y el conductor van a la guía transportista
    del recojo (no se vuelven a pedir) y la fecha se puede cambiar mientras la ruta se arma: sus solicitudes pasan a
    esa fecha y queda en su bitácora."""
    from .models import BitacoraEstado
    _editable(ruta)
    cambia = ruta.operador_id != (operador.pk if operador else None)
    placa = (placa or '').strip().upper()[:15]
    if not placa and operador is not None:
        ficha = OperadorRecojo.objects.filter(usuario=operador).first()
        placa = (ficha.placa if ficha else '').upper()[:15]
    if conductor is None:
        conductor = conductor_de(operador)
    campos = ['operador', 'placa', 'conductor']
    nueva_fecha = fecha is not None and fecha != ruta.fecha
    if nueva_fecha:
        if ruta.estado != 'ARMANDO':
            raise ErrorRuta(f'La ruta {ruta.numero} ya salió: no se puede cambiar su fecha.')
        ruta.fecha = fecha
        campos.append('fecha')
    ruta.operador, ruta.placa, ruta.conductor = operador, placa, conductor
    ruta.save(update_fields=campos)
    pendientes_ruta = ruta.paradas.filter(estado='ASIGNADO')
    pendientes_ruta.update(operador=operador)
    if nueva_fecha:
        pendientes_ruta.update(fecha_recojo=fecha)
        quien = (operador.get_full_name() or operador.username) if operador else 'cualquier operador'
        for sol in pendientes_ruta:
            BitacoraEstado.objects.create(solicitud=sol, de=sol.get_estado_display(), a=sol.get_estado_display(),
                                          usuario=usuario if _es_usuario(usuario) else None, origen='PANTALLA',
                                          detalle=f'Ruta {ruta.numero}: {quien} · recojo el {fecha:%d/%m/%Y}'[:250])
    if cambia and salida_de(operador):
        ordenar_por_cercania(ruta)


def fecha_sugerida(ruta):
    """v1.117.41: la fecha que pidieron en el correo las solicitudes pendientes de la ruta (la más temprana)."""
    fechas = [f for f in ruta.paradas.filter(estado='ASIGNADO').values_list('fecha_recojo', flat=True) if f]
    return min(fechas) if fechas else None


def iniciar(ruta):
    _editable(ruta)
    if ruta.operador_id is None:
        raise ErrorRuta('Asigne el operador antes de iniciar la ruta.')
    if not ruta.paradas.exists():
        raise ErrorRuta('La ruta no tiene paradas.')
    ruta.estado = 'EN_CURSO'
    ruta.save(update_fields=['estado'])


@transaction.atomic
def eliminar(ruta):
    """Deshace la ruta (solo si sigue en «Armando»): sus solicitudes vuelven a «sin ruta»."""
    if ruta.estado != 'ARMANDO':
        raise ErrorRuta(f'La ruta {ruta.numero} ya salió: no se puede deshacer.')
    ruta.paradas.update(ruta=None, orden_ruta=0)
    ruta.delete()


def al_recoger(solicitud):
    """Después de un recojo: guarda la ubicación del almacén si la ficha no la tiene y cierra la ruta si ya no le
    quedan paradas por recoger."""
    if solicitud.latitud is not None and solicitud.longitud is not None:
        ClienteLogistico.objects.filter(tercero_id=solicitud.cliente_id, almacen_latitud__isnull=True).update(
            almacen_latitud=solicitud.latitud, almacen_longitud=solicitud.longitud)
    ruta = solicitud.ruta
    if ruta is not None and ruta.estado != 'CERRADA' and not ruta.paradas.filter(estado='ASIGNADO').exists():
        ruta.estado = 'CERRADA'
        ruta.save(update_fields=['estado'])


def _lugar(d):
    if d['lat'] is not None and d['fuente'] != 'distrito':
        return f"{d['lat']},{d['lon']}"
    sol = d['sol']
    return ', '.join(x for x in (sol.almacen, d['distrito'], 'Lima, Perú') if x)


def _lugar_salida(o):
    if o is None:
        return ''
    if o['fuente'] == 'operador (distrito)' and o['texto']:
        return f"{o['texto']}, Lima, Perú"  # sin coordenadas exactas, mejor la dirección escrita
    return f"{o['lat']},{o['lon']}"


def _almacen_go():
    b = base()
    return f'{b[0]},{b[1]}' if b else (ConfigOperador.actual().base_direccion or '')


def entregas(detalles):
    """v1.117.24: dónde deja el operador de recojo lo que recoge: la agencia de embarque de la ruta de destino de
    cada guía. [{'agencia', 'direccion', 'ubigeo', 'destinos', 'guias'}], la que lleva más guías primero."""
    lugares = {}
    for d in detalles:
        for g in d.get('guias', []):
            c = g.consolidado
            if c is None:
                continue
            clave = (c.transportista_id, c.embarque_direccion)
            # v1.117.49: con la sede registrada, el nombre comercial de la agencia y el de la sede
            sede = c.sede_embarque
            nombre = str(sede.agencia) if sede else (c.transportista.nombre if c.transportista_id else '')
            x = lugares.setdefault(clave, {'agencia': c.transportista, 'nombre': nombre,
                                           'sede': sede.nombre if sede else '', 'direccion': c.embarque_direccion,
                                           'ubigeo': c.embarque_ubigeo, 'destinos': [], 'guias': 0})
            if c.destino not in x['destinos']:
                x['destinos'].append(c.destino)
            x['guias'] += 1
    return sorted(lugares.values(), key=lambda x: -x['guias'])


def enlace_google(ruta, detalles=None):
    """Recorrido en Google Maps: sale de la casa del operador (o de la base de Go), pasa por las paradas pendientes en
    orden y termina en la agencia de embarque donde se deja la carga (no hay almacén de Go; si la carga va a varias
    agencias o aún no se planifica, en la base de Go). Google abre hasta 10 paradas: con más, el enlace lleva las
    primeras."""
    detalles = detalles if detalles is not None else [detalle(s) for s in ruta.paradas_en_orden()]
    puntos = [_lugar(d) for d in detalles if d['sol'].estado == 'ASIGNADO'][:MAX_GOOGLE]
    if not puntos:
        return ''
    sale = _lugar_salida(origen(ruta))
    agencias = [x for x in entregas(detalles) if x['direccion']]
    if len(agencias) == 1:
        fin = ', '.join(p for p in (agencias[0]['direccion'], distrito(agencias[0]['ubigeo'])) if p)
    else:
        fin = _almacen_go()
    if fin:
        destino, intermedios = fin, puntos[:9]
    else:
        destino, intermedios = puntos[-1], puntos[:-1][:9]
    url = f'https://www.google.com/maps/dir/?api=1&travelmode=driving&destination={quote(destino)}'
    if sale:
        url += f'&origin={quote(sale)}'
    if intermedios:
        url += f"&waypoints={quote('|'.join(intermedios))}"
    return url


def ruta_del_operador(usuario, fecha=None):
    """La ruta de hoy del operador (en curso o armada y asignada a él) para el celular. v1.117.48: si ya la cerró, la
    sigue viendo el resto del día («3 de 3 recogidas» y dónde dejar la carga)."""
    from django.db.models import Case, IntegerField, Value, When
    fecha = fecha or timezone.localdate()
    return RutaRecojo.objects.filter(operador=usuario, fecha=fecha) \
        .annotate(prioridad=Case(When(estado='EN_CURSO', then=Value(0)), When(estado='ARMANDO', then=Value(1)),
                                 default=Value(2), output_field=IntegerField())) \
        .order_by('prioridad', 'id').first()
