"""v1.117.31: formato del pedido de recojo (para cualquier canal que llegue al CRM).

v1.117.32: el pedido ya no lleva guías: las guías entran a la solicitud recién cuando el operador las escanea en el
almacén del cliente (destino por destino). El mensaje dice de dónde se recoge, a dónde va, qué producto y cuántos
bultos, con estas líneas (en el cuerpo del correo o del WhatsApp) o con la plantilla Excel adjunta:

    RECOJO: Av. Los Frutales 450 Int. 3, La Molina
    CONTACTO: Juan Pérez 999 999 999
    FECHA: 29/11/2026
    ENTREGA: Av. Sánchez Cerro 1250, Piura - Piura - Piura
    PRODUCTO: Mochilas y cartucheras
    CANTIDAD: 5
    ENTREGA: Mall Iquitos, San Juan Bautista - Maynas - Loreto
    PRODUCTO: Útiles escolares
    CANTIDAD: 12
    RECOJO: (otra dirección de recojo, con sus propias ENTREGA)

Cada RECOJO es una solicitud de recojo (una parada de la ruta). Cada ENTREGA es un destino. CONTACTO y FECHA son
opcionales y van con el RECOJO de arriba. PRODUCTO (el tipo de producto) y CANTIDAD (bultos; también «BULTOS») van con
la ENTREGA de arriba; escritos antes de la primera ENTREGA valen para el RECOJO. El producto es lo que dice la guía
transportista («MOCHILAS Y CARTUCHERAS SEGÚN GUÍA NRO. …»). GUIAS sigue aceptándose si el cliente la escribe, pero no
se exige. Lo que no cumple el formato deja la solicitud «Observada» (no sale a ruta hasta que logística la revise)."""
import io
import re

from . import lector_qr

PATRON_GUIA = re.compile(r'\b([A-Z][A-Z0-9]{3})\s*-\s*0*(\d{1,8})\b')
LINEA = re.compile(r'^\s*[*_\-•]*\s*(RECOJO|RECOGER|ENTREGA|DESTINO|GU[IÍ]AS?|CONTACTO|FECHA|BULTOS|CANTIDAD|'
                   r'UBIGEO|TIPO\s+DE\s+PRODUCTOS?|PRODUCTOS?|MERCADER[IÍ]A|ITEM)'
                   r'\s*(?:\d+\s*)?[*_]*\s*[:=]\s*[*_]*\s*(.*?)\s*[*_]*\s*$', re.IGNORECASE)
COLUMNAS = [('recojo', 'Dirección de recojo'), ('recojo_distrito', 'Distrito de recojo'), ('contacto', 'Contacto'),
            ('fecha', 'Fecha de recojo'), ('entrega', 'Dirección de entrega'),
            ('entrega_lugar', 'Distrito - provincia - departamento de entrega'), ('producto', 'Tipo de producto'),
            ('bultos', 'Cantidad (bultos)')]
COLUMNA_GUIA = ('guia', 'Guía (serie-número)')  # v1.117.32: ya no va en la plantilla; si el cliente la agrega, se lee


def _clave(etiqueta):
    e = lector_qr._sin_tildes(etiqueta).upper()
    if e in ('RECOJO', 'RECOGER'):
        return 'RECOJO'
    if e in ('ENTREGA', 'DESTINO'):
        return 'ENTREGA'
    if e.startswith('GUIA'):
        return 'GUIAS'
    if e.startswith(('TIPO', 'PRODUCTO', 'MERCADER', 'ITEM')):
        return 'PRODUCTO'
    if e == 'CANTIDAD':
        return 'BULTOS'
    return e


def _producto(texto):
    return re.sub(r'\s+', ' ', texto or '').strip()[:100]


def guias_de_texto(texto):
    """['T003-15387', …] sin ceros a la izquierda en el número."""
    vistos = []
    for serie, numero in PATRON_GUIA.findall((texto or '').upper()):
        g = f'{serie}-{int(numero)}'
        if g not in vistos:
            vistos.append(g)
    return vistos


def ubigeo_aproximado(texto, recojo=False):
    """Ubigeo de una dirección: con departamento, provincia y distrito (o el código de 6 dígitos); si solo trae el
    distrito, el de ese nombre (en el recojo, primero Lima y Callao). '' si no se reconoce."""
    exacto = lector_qr.ubigeo_de_texto(texto)
    if exacto:
        return exacto
    from core import ubigeo
    plano = ' ' + re.sub(r'[^A-Z0-9]+', ' ', lector_qr._sin_tildes(texto or '').upper()) + ' '
    candidatos = []
    for codigo, (dep, prov, dist) in ubigeo.tabla().items():
        nombre = ' ' + re.sub(r'[^A-Z0-9]+', ' ', lector_qr._sin_tildes(dist).upper()).strip() + ' '
        if nombre in plano:
            extra = sum(' ' + re.sub(r'[^A-Z0-9]+', ' ', lector_qr._sin_tildes(x).upper()).strip() + ' ' in plano
                        for x in (prov, dep))
            preferido = recojo and codigo[:2] in ('15', '07')
            candidatos.append((extra, preferido, len(nombre), codigo))
    if not candidatos:
        return ''
    candidatos.sort(reverse=True)
    mejor = candidatos[0]
    empatados = [c for c in candidatos if c[:3] == mejor[:3]]
    return mejor[3] if len(empatados) == 1 else ''


def _recojo_nuevo(direccion):
    return {'direccion': direccion, 'ubigeo': ubigeo_aproximado(direccion, recojo=True), 'contacto': '',
            'fecha': None, 'bultos': None, 'producto': '', 'entregas': []}


def _entrega_nueva(direccion):
    return {'direccion': direccion, 'ubigeo': ubigeo_aproximado(direccion), 'producto': '', 'bultos': None,
            'guias': []}


def _completar(recojos):
    """El PRODUCTO escrito en el RECOJO (antes de su primera ENTREGA) vale para las entregas que no dicen el suyo; los
    bultos del RECOJO, si no los dio, son la suma de los de sus entregas."""
    for r in recojos:
        for e in r['entregas']:
            e['producto'] = e['producto'] or r.get('producto', '')
        if r['bultos'] is None and any(e.get('bultos') for e in r['entregas']):
            r['bultos'] = sum(e.get('bultos') or 0 for e in r['entregas'])
    return recojos


def _numero(texto):
    n = re.search(r'\d+', texto or '')
    return int(n.group()) if n else None


def _unir_cortadas(texto):
    """v1.117.53: Gmail y otros cortan las líneas largas (unos 76 caracteres): la línea sin etiqueta que sigue, sin
    línea en blanco, a una RECOJO o ENTREGA es la continuación de su dirección («…módulo» + «A-01, Punta Hermosa»)."""
    salida = []
    for linea in (texto or '').splitlines():
        previa = salida[-1] if salida else ''
        m = LINEA.match(previa) if previa.strip() else None
        if linea.strip() and m and not LINEA.match(linea) and _clave(m.group(1)) in ('RECOJO', 'ENTREGA'):
            salida[-1] = f'{previa.rstrip()} {linea.strip()}'
        else:
            salida.append(linea)
    return salida


def leer_texto(texto):
    """{'recojos': [...], 'errores': [...]} del cuerpo del mensaje. Sin ninguna línea RECOJO/ENTREGA: recojos vacío."""
    from .servicios import _fecha_texto
    recojos, errores = [], []
    recojo = entrega = None
    for numero, linea in enumerate(_unir_cortadas(texto), 1):
        m = LINEA.match(linea)
        if not m:
            continue
        clave, valor = _clave(m.group(1)), m.group(2).strip()
        if clave == 'RECOJO':
            if not valor:
                errores.append(f'Línea {numero}: RECOJO sin dirección.')
                continue
            recojo, entrega = _recojo_nuevo(valor), None
            recojos.append(recojo)
        elif clave == 'ENTREGA':
            if recojo is None:
                errores.append(f'Línea {numero}: ENTREGA antes de RECOJO (falta la dirección de recojo).')
                recojo = _recojo_nuevo('')
                recojos.append(recojo)
            if not valor:
                errores.append(f'Línea {numero}: ENTREGA sin dirección.')
            entrega = _entrega_nueva(valor)
            recojo['entregas'].append(entrega)
        elif clave == 'GUIAS':
            guias = guias_de_texto(valor)
            if entrega is None:
                errores.append(f'Línea {numero}: GUIAS sin ENTREGA arriba (no se sabe a dónde van '
                               f'{", ".join(guias) or "esas guías"}).')
                continue
            if not guias:
                errores.append(f'Línea {numero}: GUIAS sin ninguna guía con el formato SERIE-NÚMERO (ej. T003-15387).')
            entrega['guias'] += [g for g in guias if g not in entrega['guias']]
        elif clave == 'PRODUCTO':
            if entrega is not None:
                entrega['producto'] = _producto(valor)
            elif recojo is not None:
                recojo['producto'] = _producto(valor)
        elif recojo is not None:
            if clave == 'CONTACTO':
                recojo['contacto'] = valor[:120]
            elif clave == 'FECHA':
                recojo['fecha'] = _fecha_texto(valor)
            elif clave == 'BULTOS':
                (entrega or recojo)['bultos'] = _numero(valor)
            elif clave == 'UBIGEO' and re.fullmatch(r'\d{6}', valor):
                (entrega or recojo)['ubigeo'] = valor
    return {'recojos': _completar(recojos), 'errores': errores}


def _texto_celda(v):
    if v is None:
        return ''
    if hasattr(v, 'strftime'):
        return v.strftime('%d/%m/%Y')
    return str(v).strip()


def leer_excel(contenido):
    """La plantilla Excel: una fila por destino (v1.117.32; antes, por guía). Devuelve lo mismo que leer_texto (o None
    si no es la plantilla)."""
    from .servicios import _fecha_texto
    try:
        from openpyxl import load_workbook
        libro = load_workbook(io.BytesIO(contenido), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001  (no es un Excel válido)
        return None
    for hoja in libro.worksheets:
        filas = hoja.iter_rows(values_only=True)
        indice = None
        for numero, fila in enumerate(filas, 1):
            celdas = [lector_qr._sin_tildes(_texto_celda(c)).lower() for c in fila]
            if indice is None:
                if any('recojo' in c for c in celdas) and any('entrega' in c for c in celdas):
                    indice = {}
                    for i, c in enumerate(celdas):
                        for campo, titulo in [*COLUMNAS, COLUMNA_GUIA]:
                            if campo not in indice and c and c == lector_qr._sin_tildes(titulo).lower():
                                indice[campo] = i
                    for i, c in enumerate(celdas):  # títulos parecidos (si cambiaron un poco la plantilla)
                        if 'recojo' in c and 'direcci' in c:
                            indice.setdefault('recojo', i)
                        elif 'entrega' in c and 'direcci' in c:
                            indice.setdefault('entrega', i)
                        elif 'guia' in c:
                            indice.setdefault('guia', i)
                        elif 'producto' in c or c in ('item', 'mercaderia'):
                            indice.setdefault('producto', i)
                        elif 'bulto' in c or 'cantidad' in c:
                            indice.setdefault('bultos', i)
                    recojos, errores, por_dir = [], [], {}
                continue
            valores = {campo: _texto_celda(fila[i]) if i < len(fila) else '' for campo, i in indice.items()}
            if not any(valores.values()):
                continue
            dir_recojo = ', '.join(filter(None, [valores.get('recojo', ''), valores.get('recojo_distrito', '')]))
            dir_entrega = ', '.join(filter(None, [valores.get('entrega', ''), valores.get('entrega_lugar', '')]))
            if not dir_recojo or not dir_entrega:
                falta = [n for n, v in (('dirección de recojo', dir_recojo), ('dirección de entrega', dir_entrega))
                         if not v]
                errores.append(f'Excel, fila {numero}: falta {", ".join(falta)}.')
                if not dir_recojo:
                    continue
            recojo = por_dir.get(dir_recojo.upper())
            if recojo is None:
                recojo = por_dir[dir_recojo.upper()] = _recojo_nuevo(dir_recojo)
                recojos.append(recojo)
            recojo['contacto'] = recojo['contacto'] or valores.get('contacto', '')[:120]
            recojo['fecha'] = recojo['fecha'] or _fecha_texto(valores.get('fecha', ''))
            if not dir_entrega:
                continue
            entrega = next((e for e in recojo['entregas'] if e['direccion'].upper() == dir_entrega.upper()), None)
            if entrega is None:
                entrega = _entrega_nueva(dir_entrega)
                recojo['entregas'].append(entrega)
            bultos = _numero(valores.get('bultos', ''))
            if bultos:
                entrega['bultos'] = (entrega['bultos'] or 0) + bultos
            entrega['guias'] += [g for g in guias_de_texto(valores.get('guia', '')) if g not in entrega['guias']]
            producto = _producto(valores.get('producto', ''))
            if producto and producto.upper() not in entrega['producto'].upper():
                entrega['producto'] = _producto(', '.join(filter(None, [entrega['producto'], producto])))
        if indice is not None:
            return {'recojos': _completar(recojos), 'errores': errores}
    return None


def leer(texto, excels=()):
    """El pedido del mensaje: del texto y de las plantillas Excel adjuntas (se suman)."""
    pedido = leer_texto(texto)
    for nombre, contenido in excels:
        del_excel = leer_excel(contenido)
        if del_excel is None:
            continue
        pedido['recojos'] += del_excel['recojos']
        pedido['errores'] += [f'{nombre}: {e}' for e in del_excel['errores']]
    return pedido


TEXTO_FORMATO = """RECOJO: Av. Los Frutales 450 Int. 3, La Molina
CONTACTO: Juan Pérez 999 999 999
FECHA: 29/11/2026

ENTREGA: Av. Sánchez Cerro 1250, Piura - Piura - Piura
PRODUCTO: Mochilas y cartucheras
CANTIDAD: 5

ENTREGA: Mall Iquitos, San Juan Bautista - Maynas - Loreto
PRODUCTO: Útiles escolares
CANTIDAD: 12"""


def plantilla_excel():
    """Bytes de la plantilla Excel del pedido (una fila por destino), con un ejemplo y las instrucciones."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation
    libro = Workbook()
    hoja = libro.active
    hoja.title = 'Pedido de recojo'
    hoja.append([titulo for _, titulo in COLUMNAS])
    verde = PatternFill('solid', fgColor='76BD04')
    for celda in hoja[1]:
        celda.font, celda.fill = Font(bold=True, color='FFFFFF'), verde
        celda.alignment = Alignment(wrap_text=True, vertical='center')
    ejemplo = [
        ['Av. Los Frutales 450 Int. 3', 'La Molina', 'Juan Pérez 999 999 999', '29/11/2026',
         'Av. Sánchez Cerro 1250', 'Piura - Piura - Piura', 'Mochilas y cartucheras', 5],
        ['Av. Los Frutales 450 Int. 3', 'La Molina', 'Juan Pérez 999 999 999', '29/11/2026',
         'Mall Iquitos', 'San Juan Bautista - Maynas - Loreto', 'Útiles escolares', 12],
    ]
    gris = Font(color='808080', italic=True)
    for fila in ejemplo:
        hoja.append(fila)
        for celda in hoja[hoja.max_row]:
            celda.font = gris
    for letra, ancho in zip('ABCDEFGH', (38, 18, 24, 14, 38, 30, 26, 12)):
        hoja.column_dimensions[letra].width = ancho
    hoja.row_dimensions[1].height = 32
    hoja.freeze_panes = 'A2'
    numeros = DataValidation(type='whole', operator='greaterThanOrEqual', formula1='1', allow_blank=True)
    hoja.add_data_validation(numeros)
    numeros.add('H2:H500')
    ayuda = libro.create_sheet('Instrucciones')
    for linea in [
        'Pedido de recojo: una fila por destino.',
        '',
        '1. Dirección y distrito de recojo: dónde recogemos (la misma en todas las filas de ese almacén).',
        '   Si hay otro almacén, escriba sus filas con su propia dirección: cada dirección es una parada.',
        '2. Contacto y fecha de recojo: opcionales.',
        '3. Dirección de entrega y «distrito - provincia - departamento»: a dónde va.',
        '4. Tipo de producto: qué se envía a ese destino (ej. Mochilas, Monitores, Útiles escolares).',
        '5. Cantidad: cuántos bultos van a ese destino.',
        '6. No hace falta poner ni adjuntar las guías: se registran al escanearlas en el recojo.',
        '',
        'Borre las filas de ejemplo (en gris) antes de enviar.',
        '',
        'Si prefiere, en lugar del Excel escriba en el cuerpo del correo o del WhatsApp:',
        *TEXTO_FORMATO.splitlines(),
    ]:
        ayuda.append([linea])
    ayuda.column_dimensions['A'].width = 100
    ayuda['A1'].font = Font(bold=True, size=13)
    salida = io.BytesIO()
    libro.save(salida)
    return salida.getvalue()
