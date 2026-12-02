from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from core.models import Almacen, ElectronicoMixin, Producto, Tercero

D0 = Decimal('0')

# Catálogo 20 SUNAT — motivos de traslado
MOTIVOS_TRASLADO = [
    ('01', '01 Venta'),
    ('14', '14 Venta sujeta a confirmación del comprador'),
    ('03', '03 Venta con entrega a terceros'),
    ('02', '02 Compra'),
    ('04', '04 Traslado entre establecimientos de la misma empresa'),
    ('18', '18 Traslado emisor itinerante CP'),
    ('05', '05 Consignación'),
    ('06', '06 Devolución'),
    ('07', '07 Recojo de bienes transformados'),
    ('08', '08 Importación'),
    ('09', '09 Exportación'),
    ('17', '17 Traslado de bienes para transformación'),
    ('19', '19 Traslado a zona primaria'),
    ('13', '13 Otros'),
]
MODALIDADES = [('01', 'Transporte público'), ('02', 'Transporte privado')]


class Vehiculo(models.Model):
    placa = models.CharField(max_length=10, unique=True)
    marca = models.CharField(max_length=50, blank=True)
    modelo = models.CharField(max_length=50, blank=True)
    certificado = models.CharField('TUCE / Certificado MTC', max_length=30, blank=True,
                                   help_text='Tarjeta Única de Circulación (si aplica)')
    activo = models.BooleanField(default=True)
    # el vehículo es un equipo del maestro único (FLO-01): documentos, lecturas, combustible, mantenimiento y costos
    equipo = models.OneToOneField('produccion.Equipo', on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='vehiculo', editable=False)

    class Meta:
        ordering = ['placa']
        verbose_name = 'vehículo'

    def __str__(self):
        return f'{self.placa} {self.marca}'.strip()

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        from flota.servicios import equipo_de_vehiculo
        equipo_de_vehiculo(self)  # su equipo del maestro de flota, con la placa al día


class Conductor(models.Model):
    TIPOS_DOC = [('1', 'DNI'), ('4', 'Carné de extranjería'), ('7', 'Pasaporte')]
    tipo_doc = models.CharField('Tipo doc.', max_length=1, choices=TIPOS_DOC, default='1')
    numero_doc = models.CharField('N° documento', max_length=15, unique=True)
    nombres = models.CharField(max_length=100)
    apellidos = models.CharField(max_length=100)
    licencia = models.CharField('N° licencia de conducir', max_length=20)
    licencia_categoria = models.CharField('Categoría de la licencia', max_length=10, blank=True,
                                          help_text='Ej. A-IIb, A-IIIc')
    licencia_vencimiento = models.DateField('Vence la licencia', null=True, blank=True)
    trabajador = models.ForeignKey('planillas.Trabajador', on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='+', help_text='Si es trabajador de la planilla')
    activo = models.BooleanField(default=True)

    class Meta:
        ordering = ['apellidos', 'nombres']
        verbose_name_plural = 'conductores'

    def __str__(self):
        return f'{self.apellidos}, {self.nombres} ({self.licencia})'


class GuiaRemision(ElectronicoMixin):
    TIPOS = [('09', 'Guía de remisión remitente'), ('31', 'Guía de remisión transportista')]
    EFECTOS_STOCK = [
        ('NINGUNO', 'No mueve almacén'),
        ('SALIDA', 'Salida del almacén de origen'),
        ('ENTRADA', 'Entrada al almacén de destino'),
        ('TRASLADO', 'Traslado entre almacenes (origen → destino)'),
    ]
    ESTADOS = [('EMITIDA', 'Emitida'), ('ANULADA', 'Anulada')]
    UNIDADES_PESO = [('KGM', 'Kilogramos'), ('TNE', 'Toneladas')]

    tipo = models.CharField(max_length=2, choices=TIPOS, default='09')
    serie = models.CharField(max_length=4, blank=True)
    numero = models.CharField('Número', max_length=10, blank=True)
    fecha_emision = models.DateField('Fecha emisión', default=timezone.localdate)
    fecha_traslado = models.DateField('Inicio de traslado', default=timezone.localdate)
    motivo_traslado = models.CharField('Motivo de traslado', max_length=2, choices=MOTIVOS_TRASLADO, default='01')
    descripcion_motivo = models.CharField('Descripción del motivo', max_length=100, blank=True,
                                          help_text='Obligatorio si el motivo es 13 Otros')
    modalidad = models.CharField(max_length=2, choices=MODALIDADES, default='02')

    remitente = models.ForeignKey(Tercero, on_delete=models.PROTECT, null=True, blank=True, related_name='guias_remitente',
                                  help_text='Solo guía transportista: quien envía la mercadería')
    destinatario = models.ForeignKey(Tercero, on_delete=models.PROTECT, related_name='guias_destinatario')
    transportista = models.ForeignKey(Tercero, on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='guias_transportista',
                                      help_text='Empresa de transporte (modalidad pública)')
    vehiculo = models.ForeignKey(Vehiculo, on_delete=models.PROTECT, null=True, blank=True, verbose_name='Vehículo')
    conductor = models.ForeignKey(Conductor, on_delete=models.PROTECT, null=True, blank=True)
    # guía transportista (SUNAT, observación 4388): indicador de pagador del flete; si es un tercero, quién paga
    PAGADORES_FLETE = [('REMITENTE', 'Remitente'), ('SUBCONTRATADOR', 'Subcontratador'), ('TERCERO', 'Tercero')]
    pagador_flete = models.CharField('Quién paga el flete', max_length=14, choices=PAGADORES_FLETE,
                                     default='REMITENTE', help_text='Solo guía transportista')
    pagador = models.ForeignKey(Tercero, on_delete=models.PROTECT, null=True, blank=True, related_name='+',
                                verbose_name='Tercero que paga el flete',
                                help_text='Solo si paga un tercero: su RUC (o DNI) y razón social')

    partida_ubigeo = models.CharField('Ubigeo partida', max_length=6)
    partida_direccion = models.CharField('Dirección de partida', max_length=250)
    llegada_ubigeo = models.CharField('Ubigeo llegada', max_length=6)
    llegada_direccion = models.CharField('Dirección de llegada', max_length=250)

    peso_bruto = models.DecimalField('Peso bruto total', max_digits=12, decimal_places=3, default=Decimal('1'))
    unidad_peso = models.CharField('Unidad de peso', max_length=3, choices=UNIDADES_PESO, default='KGM')
    numero_bultos = models.PositiveIntegerField('N° de bultos', default=1)

    venta = models.ForeignKey('ventas.Venta', on_delete=models.SET_NULL, null=True, blank=True, related_name='guias',
                              verbose_name='Comprobante de venta relacionado')
    compra = models.ForeignKey('compras.Compra', on_delete=models.SET_NULL, null=True, blank=True, related_name='guias',
                               verbose_name='Comprobante de compra relacionado')
    doc_relacionado = models.CharField('Otro doc. relacionado', max_length=40, blank=True,
                                       help_text='Formato: TIPO SERIE-NÚMERO (ej. 09 T001-00000015)')

    efecto_stock = models.CharField('Efecto en almacén', max_length=8, choices=EFECTOS_STOCK, default='NINGUNO')
    almacen_origen = models.ForeignKey(Almacen, on_delete=models.PROTECT, null=True, blank=True,
                                       related_name='guias_salida', verbose_name='Almacén de origen')
    almacen_destino = models.ForeignKey(Almacen, on_delete=models.PROTECT, null=True, blank=True,
                                        related_name='guias_entrada', verbose_name='Almacén de destino')
    stock_aplicado = models.BooleanField(default=False, editable=False)

    observaciones = models.TextField(blank=True)
    sunat_ticket = models.CharField('Ticket SUNAT', max_length=60, blank=True, editable=False,
                                    help_text='Envío directo: SUNAT recibe la guía con un ticket y responde después')
    estado = models.CharField(max_length=8, choices=ESTADOS, default='EMITIDA')
    motivo_anulacion = models.CharField('Motivo de anulación', max_length=250, blank=True)
    anulado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='+')
    anulado_en = models.DateTimeField(null=True, blank=True)
    creado = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-fecha_emision', '-id']
        unique_together = [('tipo', 'serie', 'numero')]
        verbose_name = 'guía de remisión'
        verbose_name_plural = 'guías de remisión'

    def __str__(self):
        return f'{self.get_tipo_display()} {self.numero_completo}'

    @property
    def numero_completo(self):
        return f'{self.serie}-{self.numero}'

    def calcular_totales(self):
        """Compatibilidad con guardar_documento (las guías no tienen importes)."""

    # ---- almacén
    def _movimientos_stock(self):
        """[(almacen, signo)] según el efecto configurado."""
        return {
            'SALIDA': [(self.almacen_origen, -1)],
            'ENTRADA': [(self.almacen_destino, 1)],
            'TRASLADO': [(self.almacen_origen, -1), (self.almacen_destino, 1)],
        }.get(self.efecto_stock, [])

    def aplicar_stock(self):
        if self.stock_aplicado or self.estado == 'ANULADA' or self.tipo != '09':
            return
        movs = self._movimientos_stock()
        if not movs:
            return
        for item in self.items.select_related('producto'):
            if item.producto and item.producto.es_inventariable:
                for almacen, signo in movs:
                    # traslado: entra al destino con los mismos lotes que salieron del origen
                    item.producto.mover_stock(signo * item.cantidad, str(self), fecha=self.fecha_traslado,
                                              almacen=almacen or Almacen.principal(), origen='GUIA',
                                              lotes_de=str(self) if signo > 0 and len(movs) > 1 else None,
                                              destino=self.almacen_destino if signo < 0 else None)
        self.stock_aplicado = True
        self.save(update_fields=['stock_aplicado'])

    def revertir_stock(self):
        if not self.stock_aplicado:
            return
        for item in self.items.select_related('producto'):
            if item.producto and item.producto.es_inventariable:
                for almacen, signo in self._movimientos_stock():
                    item.producto.mover_stock(-signo * item.cantidad, f'Reversión {self}',
                                              fecha=self.fecha_traslado, almacen=almacen or Almacen.principal(), origen='GUIA',
                                              lotes_de=str(self))
        self.stock_aplicado = False
        self.save(update_fields=['stock_aplicado'])


class GuiaItem(models.Model):
    documento = models.ForeignKey(GuiaRemision, on_delete=models.CASCADE, related_name='items')
    producto = models.ForeignKey(Producto, on_delete=models.PROTECT, null=True, blank=True)
    descripcion = models.CharField('Descripción', max_length=250)
    unidad = models.CharField('U.M.', max_length=5, choices=Producto.UNIDADES, default='NIU')
    cantidad = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('1'))

    class Meta:
        ordering = ['id']  # en el orden en que se registraron (PostgreSQL no lo garantiza sin esto)


class DocumentoRelacionado(models.Model):
    """Documentos relacionados adicionales de la guía (catálogo 61), además de su comprobante o su doc_relacionado:
    la guía consolidada del operador logístico lleva todas las guías de sus clientes, y la del último tramo la del
    cliente, la consolidada y la del transportista."""
    guia = models.ForeignKey(GuiaRemision, on_delete=models.CASCADE, related_name='relacionados')
    tipo = models.CharField('Tipo (catálogo 61)', max_length=2, default='09')
    numero = models.CharField('Serie-número', max_length=30)
    emisor_ruc = models.CharField('RUC del emisor', max_length=11, blank=True)

    class Meta:
        ordering = ['id']
        verbose_name = 'documento relacionado'
        verbose_name_plural = 'documentos relacionados'

    def __str__(self):
        return f'{self.tipo} {self.numero}'


class RegistroGarita(models.Model):
    """Control de garita: ingreso y salida de vehículos con mercadería, contra la orden de compra (recepción) o la
    guía (despacho), enlazado a la operación de almacén. Los montos solo los ve quien tiene «Ver montos en garita»."""
    TIPOS = [('RECEPCION', 'Ingreso de mercadería (proveedor)'), ('DESPACHO', 'Salida de mercadería (despacho)'),
             ('OTRO', 'Otro (visita, servicio, retiro)')]
    numero = models.CharField('N°', max_length=20, editable=False)
    tipo = models.CharField(max_length=10, choices=TIPOS, default='RECEPCION')
    ingreso = models.DateTimeField('Ingreso', default=timezone.now)
    salida = models.DateTimeField('Salida', null=True, blank=True)
    placa = models.CharField(max_length=10)
    conductor = models.CharField('Conductor', max_length=120)
    conductor_doc = models.CharField('DNI / licencia', max_length=20)
    transportista = models.CharField('Empresa de transporte', max_length=120, blank=True)
    tercero = models.ForeignKey(Tercero, on_delete=models.PROTECT, null=True, blank=True, related_name='+',
                                verbose_name='Proveedor / cliente')
    documento = models.CharField('Documento que presenta', max_length=60,
                                 help_text='Guía del proveedor, guía propia, orden de recojo… Ej. 09 EG01-123')
    orden_compra = models.ForeignKey('compras.OrdenCompra', on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='garita', verbose_name='Orden de compra')
    guia = models.ForeignKey(GuiaRemision, on_delete=models.PROTECT, null=True, blank=True, related_name='garita',
                             verbose_name='Guía de remisión (despacho)')
    operacion = models.ForeignKey('inventario.Operacion', on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='garita', verbose_name='Recepción / despacho de almacén')
    almacen = models.ForeignKey(Almacen, on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    bultos = models.PositiveIntegerField('Bultos', default=0)
    peso = models.DecimalField('Peso (kg)', max_digits=12, decimal_places=2, default=D0)
    observaciones = models.TextField(blank=True)
    registrado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                       related_name='+', editable=False)
    salida_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='+', editable=False)

    class Meta:
        ordering = ['-ingreso', '-id']
        verbose_name = 'registro de garita'
        verbose_name_plural = 'registros de garita'

    def __str__(self):
        return f'Garita {self.numero}'

    @property
    def en_planta(self):
        return self.salida is None

    @property
    def monto(self):
        """Valor de la mercadería (OC, venta de la guía o la operación de almacén); None si no se conoce."""
        if self.orden_compra_id:
            return self.orden_compra.moneda, self.orden_compra.total
        if self.guia_id and self.guia.venta_id:
            return self.guia.venta.moneda, self.guia.venta.total
        if self.operacion_id:
            return 'PEN', self.operacion.valor_total
        return None
