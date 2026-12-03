from django import forms

from core.forms import remoto, BootstrapMixin, validar_periodo_abierto
from core.sunat import DETRACCION_TIPOS
from core.models import Serie, Tercero

from .models import Cotizacion, ListaPrecios, PrecioLista, Venta

SERIES_DEFECTO = {'01': 'F001', '03': 'B001', '07': 'FC01', '08': 'FD01', '12': 'T001', '00': 'NV01'}


def cotizaciones_abiertas(form):
    """Cotizaciones que se pueden elegir: las no atendidas ni anuladas, más la que el documento ya tiene o trae
    (las atendidas son decenas de miles y hacían lento el formulario)."""
    from django.db.models import Q
    actuales = {str(v) for v in (form.instance.cotizacion_id, form.initial.get('cotizacion'),
                                 form.data.get(form.add_prefix('cotizacion'))) if v}
    actuales = [int(v) for v in actuales if v.isdigit()]
    return Cotizacion.objects.filter(~Q(estado__in=['ANULADO', 'ATENDIDO']) | Q(pk__in=actuales))


def campo_vendedor(form):
    """VEN-22: el vendedor es un usuario de la lista (no texto libre); un documento nuevo lo toma de quien lo
    registra (o del pedido de origen) y solo lo cambia quien tiene «Cambiar el vendedor de un documento»."""
    from django.contrib.auth import get_user_model

    from core.auditoria import usuario_actual
    usuarios = get_user_model().objects.filter(is_active=True, acceso_proveedor__isnull=True).order_by('username')
    opciones = [('', '—')] + [(u.username, f'{u.get_full_name()} ({u.username})' if u.get_full_name() else u.username)
                              for u in usuarios]
    actual = form.instance.vendedor or form.initial.get('vendedor') or ''
    if actual and actual not in {v for v, _ in opciones}:  # valores antiguos escritos a mano
        opciones.append((actual, f'{actual} (anterior)'))
    form.fields['vendedor'] = forms.ChoiceField(label='Vendedor', choices=opciones, required=False)
    usuario = usuario_actual()
    if not form.is_bound and not form.instance.pk and not form.initial.get('vendedor') and usuario is not None \
            and usuario.is_authenticated:
        form.initial['vendedor'] = usuario.username


def limpiar_vendedor(form, valor):
    """El valor permitido del vendedor: sin el permiso, el del documento (o del pedido) o el propio usuario."""
    from core.auditoria import usuario_actual
    from core.permisos import puede
    usuario = usuario_actual()
    if usuario is None or not usuario.is_authenticated:
        return valor
    permitido = form.instance.vendedor if form.instance.pk else (
        getattr(form.cleaned_data.get('cotizacion'), 'vendedor', '') or usuario.username)
    if not valor:  # vacío: el del documento o quien lo registra (PV06: antes quedaba «Vendedor: -»)
        return permitido
    if puede(usuario, 'ventas.vendedor'):
        return valor
    if valor != (permitido or ''):
        raise forms.ValidationError(f'Su usuario no cambia el vendedor (queda {permitido or "—"}): pida a quien tenga '
                                    f'«Cambiar el vendedor de un documento».')
    return valor


class VentaForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Venta
        fields = ['tipo_comprobante', 'serie', 'numero', 'tercero', 'fecha_emision', 'fecha_vencimiento',
                  'forma_pago', 'cuotas', 'dias_entre_cuotas', 'moneda', 'tipo_cambio', 'tipo_operacion',
                  'detraccion_pct', 'retencion_pct', 'percepcion_pct', 'icbper', 'otros_cargos', 'detraccion_codigo', 'valor_referencial', 'guias_referencia', 'otros_documentos', 'vendedor', 'cotizacion', 'doc_referencia',
                  'motivo_nota', 'descontar_stock', 'almacen', 'centro_costo', 'lista_precios', 'glosa']
        widgets = {'glosa': forms.Textarea(attrs={'rows': 2}),
                   'guias_referencia': forms.Textarea(attrs={'rows': 2, 'placeholder': 'EG03-00000035, T005-02721882'}),
                   'otros_documentos': forms.Textarea(attrs={'rows': 2, 'placeholder': 'OC 4500012345, Contrato 12-2026'}),
                   'detraccion_codigo': forms.Select(choices=[('', '---')] + DETRACCION_TIPOS)}
        labels = {'tercero': 'Cliente', 'numero': 'Número (vacío = automático)'}
        help_texts = {'serie': 'Vacío = serie por defecto del tipo'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['tipo_comprobante'].choices = [c for c in self.fields['tipo_comprobante'].choices
                                                   if c[0] in ('01', '03', '07', '08', '12', '00')]
        self.fields['tercero'].queryset = Tercero.objects.filter(activo=True, tipo__in=['CLIENTE', 'AMBOS'])
        remoto(self.fields['tercero'], 'clientes')
        self.fields['tercero'].widget.attrs['data-alta'] = 'CLIENTE'  # «Nuevo cliente» en otra ventana
        self.fields['serie'].widget.attrs['list'] = 'series-venta'
        self.fields['cotizacion'].queryset = cotizaciones_abiertas(self)
        self.fields['lista_precios'].queryset = ListaPrecios.objects.filter(activa=True)
        self.fields['doc_referencia'].queryset = Venta.objects.filter(
            estado='REGISTRADO').exclude(tipo_comprobante__in=['07', '08'])
        remoto(self.fields['doc_referencia'], 'ventas', perezoso=True)
        if not self.instance.pk:
            self.fields['detraccion_pct'].help_text = ('0 = el % y el código del producto, si la factura supera '
                                                       'S/ 700 (Productos › Detracción)')
        for campo in ('cuotas', 'dias_entre_cuotas'):  # opcionales: vacío = 1 cuota / días del cliente (o 30)
            self.fields[campo].required = False
        # v1.117.54: al crédito el vencimiento lo calcula el sistema (emisión + días entre cuotas)
        self.fields['cuotas'].help_text = 'Al crédito: cuotas iguales; la primera vence en la fecha de vencimiento'
        self.fields['dias_entre_cuotas'].help_text = 'Vacío = días de crédito del cliente (o 30)'
        self.fields['fecha_vencimiento'].help_text = 'Al crédito se propone la emisión + días entre cuotas; se puede cambiar'
        self.series = Serie.objects.filter(activo=True, tipo__in=['01', '03', '07', '08', '12', '00'])
        if self.instance.pk:
            # no se renumeran comprobantes emitidos
            self.fields['serie'].disabled = True
            self.fields['numero'].disabled = True
            self.fields['tipo_comprobante'].disabled = True
        campo_vendedor(self)

    def clean(self):
        data = super().clean()
        if 'vendedor' in data:
            try:
                data['vendedor'] = limpiar_vendedor(self, data['vendedor'])
            except forms.ValidationError as exc:
                self.add_error('vendedor', exc)
        if (data.get('valor_referencial') or 0) < 0:  # v1.116.6
            self.add_error('valor_referencial', 'No puede ser negativo.')
        # VEN-18: el número de cuotas en una variable (add_error quita el campo de cleaned_data: antes daba error 500)
        escrito = data.get('cuotas')
        cuotas = escrito or 1
        # v1.117.54: vacío = los días de crédito del cliente (o 30)
        dias_cuotas = data.get('dias_entre_cuotas') or (
            data['tercero'].dias_credito if data.get('tercero') else 0) or 30
        data['cuotas'], data['dias_entre_cuotas'] = cuotas, dias_cuotas
        if escrito == 0 and data.get('forma_pago') == 'CREDITO':
            self.add_error('cuotas', 'Una venta al crédito tiene al menos 1 cuota.')
        elif cuotas > 36:
            self.add_error('cuotas', 'Máximo 36 cuotas.')
        elif cuotas > 1 and data.get('forma_pago') != 'CREDITO':
            self.add_error('cuotas', 'Las cuotas son solo para ventas al crédito.')
        if not 1 <= dias_cuotas <= 365:
            self.add_error('dias_entre_cuotas', 'Entre 1 y 365 días.')
        emision, vence = data.get('fecha_emision'), data.get('fecha_vencimiento')
        if data.get('forma_pago') == 'CREDITO' and emision:
            if not vence:  # v1.117.54: vacío = emisión + días entre cuotas (antes, los días de crédito del cliente)
                from datetime import timedelta
                data['fecha_vencimiento'] = emision + timedelta(days=dias_cuotas)
                self.instance.fecha_vencimiento = data['fecha_vencimiento']
            elif vence <= emision:
                self.add_error('fecha_vencimiento', 'En una venta al crédito el vencimiento debe ser posterior a la '
                                                    'emisión (déjelo vacío: emisión + días entre cuotas).')
        tipo = data.get('tipo_comprobante')
        # v1.117.54: la forma de pago se guarda como se eligió (antes, al crédito con 1 cuota pasaba a «Contado»)
        if tipo in ('07', '08') and not data.get('doc_referencia'):
            self.add_error('doc_referencia', 'Indique el comprobante que modifica la nota.')
        if tipo in ('07', '08') and not data.get('motivo_nota'):
            self.add_error('motivo_nota', 'Indique el motivo de la nota.')
        if not self.instance.pk and tipo:
            from core.permisos import validar_serie
            error = validar_serie(data, tipo, _serie_defecto(tipo, data.get('doc_referencia')))
            if error:
                self.add_error('serie', error)
        tercero = data.get('tercero')
        if tipo == '01' and tercero and tercero.tipo_doc != '6':
            self.add_error('tercero', 'Las facturas requieren un cliente con RUC.')
        validar_periodo_abierto(self, 'fecha_emision', self.instance.periodo if self.instance.pk else None)
        from inventario.cierre import error_cierre
        if data.get('descontar_stock') and tipo in ('01', '03', '12', '00', '07') and \
                error_cierre(data.get('fecha_emision')):
            self.add_error('fecha_emision', error_cierre(data.get('fecha_emision')))
        if self.instance.pk and self.instance.stock_aplicado and error_cierre(self.instance.fecha_emision):
            self.add_error(None, error_cierre(self.instance.fecha_emision))
        if self.instance.pk and data.get('descontar_stock') and \
                self.instance.operaciones_inventario.filter(estado='CONFIRMADO', tipo__clase='SALIDA').exists():
            self.add_error('descontar_stock', 'Este comprobante ya tiene despachos (salida por ventas) en Inventario. '
                                              'Desmarque esta opción para no mover el almacén dos veces.')
        return data

    def clean_serie(self):
        serie = (self.cleaned_data.get('serie') or '').upper().strip()
        tipo = self.data.get('tipo_comprobante') or self.instance.tipo_comprobante
        letra = _letra_serie(tipo, self._referencia())
        if serie and letra and not self.instance.pk and (not serie.startswith(letra) or len(serie) != 4):
            raise forms.ValidationError(f'Para este comprobante la serie debe tener 4 caracteres y empezar con '
                                        f'"{letra}" (ej. {letra}001).')
        return serie

    def _referencia(self):
        ref_id = self.data.get('doc_referencia')
        return Venta.objects.filter(pk=ref_id).first() if ref_id else self.instance.doc_referencia

    def validate_unique(self):
        # el número se asigna en save() cuando está vacío
        if self.instance.numero:
            super().validate_unique()

    def save(self, commit=True):
        venta = self.instance
        if not venta.pk:
            tipo = venta.tipo_comprobante
            venta.serie = (venta.serie or '').upper() or _serie_defecto(tipo, venta.doc_referencia)
            if not venta.numero:
                venta.serie, venta.numero = Serie.siguiente(tipo, venta.serie)
        return super().save(commit)


def _letra_serie(tipo, referencia=None):
    """SUNAT: facturas y sus notas empiezan con F; boletas y sus notas con B."""
    if tipo == '01':
        return 'F'
    if tipo == '03':
        return 'B'
    if tipo in ('07', '08'):
        return 'B' if referencia and referencia.tipo_comprobante == '03' else 'F'
    return ''


def _serie_defecto(tipo, referencia=None):
    letra = _letra_serie(tipo, referencia)
    qs = Serie.objects.filter(tipo=tipo, activo=True)
    if letra:
        qs = qs.filter(serie__startswith=letra)
    propia = qs.values_list('serie', flat=True).first()
    if propia:
        return propia
    if tipo in ('07', '08'):
        return f'{letra}{"C" if tipo == "07" else "D"}01'
    return SERIES_DEFECTO.get(tipo, 'S001')


class CotizacionForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Cotizacion
        fields = ['tipo', 'tercero', 'fecha', 'validez_dias', 'fecha_entrega', 'vendedor', 'moneda', 'tipo_cambio',
                  'tipo_operacion', 'condicion_pago', 'glosa']
        widgets = {'glosa': forms.Textarea(attrs={'rows': 2})}
        labels = {'tercero': 'Cliente'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['tercero'].queryset = Tercero.objects.filter(activo=True, tipo__in=['CLIENTE', 'AMBOS'])
        remoto(self.fields['tercero'], 'clientes')
        self.fields['tercero'].widget.attrs['data-alta'] = 'CLIENTE'  # «Nuevo cliente» en otra ventana
        campo_vendedor(self)

    def clean_vendedor(self):
        return limpiar_vendedor(self, self.cleaned_data.get('vendedor'))

    def save(self, commit=True):
        if not self.instance.numero:
            tipo = self.instance.tipo
            serie, numero = Serie.siguiente(tipo, 'CT01' if tipo == 'COT' else 'PD01')
            self.instance.numero = f'{serie}-{numero}'
        # sin condición escrita se hereda la del cliente (cliente → pedido → factura)
        cliente = self.instance.tercero if self.instance.tercero_id else None
        if not (self.instance.condicion_pago or '').strip() and cliente is not None:
            self.instance.condicion_pago = (f'Crédito {cliente.dias_credito} días' if cliente.dias_credito
                                            else 'Contado')
        return super().save(commit)


class ListaPreciosForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = ListaPrecios
        fields = ['codigo', 'nombre', 'vigente_desde', 'vigente_hasta', 'activa']

    def clean(self):
        data = super().clean()
        desde, hasta = data.get('vigente_desde'), data.get('vigente_hasta')
        if desde and hasta and hasta < desde:
            self.add_error('vigente_hasta', 'Debe ser posterior a la fecha de inicio.')
        return data


class PrecioListaForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = PrecioLista
        fields = ['producto', 'cantidad_minima', 'precio', 'descuento_pct']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from core.models import Producto
        self.fields['producto'].queryset = Producto.objects.filter(activo=True, es_plantilla=False, puede_venderse=True)
        remoto(self.fields['producto'], 'productos_venta')

    def clean(self):
        data = super().clean()
        if data.get('cantidad_minima') is not None and data['cantidad_minima'] <= 0:
            self.add_error('cantidad_minima', 'Debe ser mayor que cero.')
        d = data.get('descuento_pct')
        if d is not None and not 0 <= d < 100:
            self.add_error('descuento_pct', 'Entre 0 y 99.99 %.')
        if data.get('precio') is not None and data['precio'] < 0:
            self.add_error('precio', 'No puede ser negativo.')
        return data


PreciosListaFormSet = forms.inlineformset_factory(ListaPrecios, PrecioLista, form=PrecioListaForm, extra=1,
                                                  can_delete=True)