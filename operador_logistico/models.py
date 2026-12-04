"""Operador logístico (Go Just In Time): solicitudes de recojo que llegan por los canales, guías del cliente que se
cargan con el QR, grupos consolidados por destino con la guía remitente de la empresa, el transporte tercero, la
llegada a destino con la guía del último tramo y la entrega con foto, DNI y firma.

Cada guía del cliente cambia de estado sola con el escaneo o la foto; el maestro de estados es configurable (nombre,
color, ícono, sigla y si es inicial) y cada cambio queda en la bitácora con quién, cuándo y el tiempo en el estado
anterior. El código del estado (ATENDIDO, CONFIRMADO…) es fijo: es lo que dispara cada cambio."""
import re
import secrets
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

D0 = Decimal('0')


def solo_digitos(texto):
    return re.sub(r'\D', '', texto or '')


# v1.117.59: tipos de carga que el operador registra al recoger cada guía (puede haber varios en una guía)
TIPOS_CARGA = [('SACOS', 'Sacos / paquetes'), ('CAJAS', 'Cajas'), ('TOPPERS', 'Toppers')]


def clave_celular(texto):
    """Los celulares se comparan por sus últimos 9 dígitos (con o sin +51, espacios o guiones)."""
    return solo_digitos(texto)[-9:]


class ConfigOperador(models.Model):
    """Configuración del módulo (una por empresa)."""
    POR = [('DESTINATARIO', 'Una guía por destinatario y punto de llegada'), ('GUIA', 'Una guía por cada guía del cliente')]
    almacen = models.ForeignKey('core.Almacen', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                verbose_name='Almacén de la empresa (punto de partida de la consolidada)')
    serie_consolidada = models.CharField('Serie de la guía consolidada', max_length=4, default='T001')
    serie_ultimo_tramo = models.CharField('Serie de la guía del último tramo', max_length=4, default='T001')
    serie_transportista = models.CharField('Serie de la guía transportista del recojo', max_length=4, default='V001',
                                           help_text='v1.117.31: la guía de remisión transportista (31) que emite la '
                                                     'empresa por la mercadería que recoge del cliente')
    motivo_traslado = models.CharField('Motivo de traslado (catálogo 20)', max_length=2, default='13',
                                       help_text='Por confirmar con el contador: la empresa traslada mercadería de '
                                                 'terceros')
    descripcion_motivo = models.CharField('Descripción del motivo', max_length=100,
                                          default='Traslado de mercadería de terceros (operador logístico)')
    ultimo_tramo_por = models.CharField('Guía del último tramo', max_length=12, choices=POR, default='DESTINATARIO',
                                        help_text='Por confirmar con Go: una por destinatario o una por cliente')
    # v1.117.15: rutas de recojo
    base_direccion = models.CharField('Punto de partida de las rutas de recojo', max_length=250, blank=True,
                                      help_text='Dirección de la base de Go: ahí termina la ruta de recojo y la carga se '
                                                'entrega a la agencia o al transportista (no es almacén)')
    base_latitud = models.DecimalField('Latitud del punto de partida', max_digits=9, decimal_places=6, null=True,
                                       blank=True, help_text='Ej. -12.046374 (en Google Maps: clic derecho sobre el '
                                                             'lugar y copiar las coordenadas)')
    base_longitud = models.DecimalField('Longitud del punto de partida', max_digits=9, decimal_places=6, null=True,
                                        blank=True)
    capacidad_kg = models.DecimalField('Capacidad por ruta (kg)', max_digits=10, decimal_places=2, default=Decimal('1000'),
                                       help_text='La sugerencia abre otra ruta al pasar este peso. 0 = sin límite')
    capacidad_bultos = models.PositiveIntegerField('Capacidad por ruta (bultos)', default=0,
                                                   help_text='0 = sin límite')
    max_paradas = models.PositiveSmallIntegerField('Paradas por ruta (máximo)', default=10,
                                                   help_text='Google Maps abre hasta 10 paradas en un solo recorrido')

    class Meta:
        verbose_name = verbose_name_plural = 'configuración del operador logístico'

    def __str__(self):
        return 'Configuración del operador logístico'

    @classmethod
    def actual(cls):
        return cls.objects.order_by('pk').first() or cls.objects.create()


class EstadoLogistico(models.Model):
    """Maestro de estados (los de applikalo, estado_recojo). El código no se edita: dispara el cambio automático."""
    # código -> (nombre, color, ícono, sigla, inicial, orden, cuándo cambia)
    BASE = {
        'ATENDIDO': ('Atendido', '#101d7e', 'bi-inbox', 'ini', True, 1, 'Inicial: la guía se registra (llega por '
                                                                       'correo con su XML)'),
        'CONFIRMADO': ('Confirmado', '#76bd04', 'bi-qr-code-scan', 'con', False, 2,
                       'El operador escanea el QR de la guía en el recojo'),
        'EN_TRAYECTO': ('En trayecto', '#FFCE00', 'bi-truck', 'tra', False, 3,
                        'Se emite la guía consolidada y sale con el transporte (no hay almacén de Go: sale del recojo)'),
        'POR_ENTREGAR': ('Por entregar', '#d26000', 'bi-geo-alt', 'pen', False, 4,
                         'El operador de destino escanea el QR de la guía consolidada y toma la foto del recibo'),
        'EN_CUSTODIA': ('En custodia', '#a61414', 'bi-house-door', 'cus', False, 5,
                        'Llegó a destino y queda en la casa del operador de destino hasta salir a reparto'),
        'EN_REPARTO': ('En reparto', '#0de00d', 'bi-signpost-split', 'rep', False, 6,
                       'Sale a reparto con la guía del último tramo hacia la ubicación del cliente'),
        'ENTREGADO': ('Entregado', '#0074a4', 'bi-check2-circle', 'ent', False, 7, 'Prueba de entrega con foto y DNI'),
        'ACTUALIZAR': ('Actualizar', '#FFCE00', 'bi-arrow-repeat', 'act', False, 8,
                       'Manual. Está dos veces en el maestro de applikalo: por confirmar con Go para qué se usa'),
        'ACTUALIZAR_2': ('Actualizar 2', '#9eb90c', 'bi-arrow-repeat', 'ac2', False, 9,
                         'Manual. Segunda fila «Actualizar» de applikalo: por confirmar con Go'),
    }
    codigo = models.CharField('Código', max_length=20, unique=True, editable=False)
    nombre = models.CharField(max_length=60)
    color = models.CharField(max_length=7, default='#6c757d', help_text='Hexadecimal, ej. #76bd04')
    icono = models.CharField('Ícono', max_length=40, blank=True, help_text='Bootstrap Icons, ej. bi-truck')
    sigla = models.CharField(max_length=5, blank=True)
    inicial = models.BooleanField('Es inicial', default=False)
    orden = models.PositiveSmallIntegerField(default=0)
    disparador = models.CharField('Cambia automáticamente cuando…', max_length=200, blank=True)
    activo = models.BooleanField(default=True)

    class Meta:
        ordering = ['orden', 'id']
        verbose_name = 'estado logístico'
        verbose_name_plural = 'estados logísticos'

    def __str__(self):
        return self.nombre

    @classmethod
    def cargar_base(cls):
        """Crea los estados que falten (no cambia los que la empresa ya editó)."""
        for codigo, (nombre, color, icono, sigla, inicial, orden, disparador) in cls.BASE.items():
            cls.objects.get_or_create(codigo=codigo, defaults={
                'nombre': nombre, 'color': color, 'icono': icono, 'sigla': sigla, 'inicial': inicial,
                'orden': orden, 'disparador': disparador})

    @classmethod
    def de(cls, codigo):
        estado = cls.objects.filter(codigo=codigo).first()
        if estado is None:
            cls.cargar_base()
            estado = cls.objects.get(codigo=codigo)
        return estado

    @classmethod
    def el_inicial(cls):
        return cls.objects.filter(inicial=True, activo=True).order_by('orden').first() or cls.de('ATENDIDO')

    @property
    def texto_contraste(self):
        """Negro o blanco según la luminosidad del color de fondo."""
        try:
            r, g, b = (int(self.color[i:i + 2], 16) for i in (1, 3, 5))
        except (ValueError, IndexError):
            return '#fff'
        return '#000' if (r * 299 + g * 587 + b * 114) / 1000 > 150 else '#fff'


class ClienteLogistico(models.Model):
    """Lo que el servicio logístico necesita de la ficha del cliente."""
    tercero = models.OneToOneField('core.Tercero', on_delete=models.CASCADE, related_name='servicio_logistico')
    almacen_direccion = models.CharField('Almacén de origen (dirección de recojo)', max_length=250, blank=True)
    almacen_ubigeo = models.CharField('Ubigeo del almacén', max_length=6, blank=True)
    almacen_referencia = models.CharField('Referencia', max_length=150, blank=True)
    contacto = models.CharField('Contacto en el almacén', max_length=120, blank=True)
    almacen_latitud = models.DecimalField('Latitud del almacén', max_digits=9, decimal_places=6, null=True, blank=True,
                                          help_text='Vacía: se aprende sola en el primer recojo (GPS del celular)')
    almacen_longitud = models.DecimalField('Longitud del almacén', max_digits=9, decimal_places=6, null=True,
                                           blank=True)
    dia_corte = models.PositiveSmallIntegerField(
        'Día de corte de facturación', default=0,
        help_text='Día del mes en que se le factura lo acumulado (1 a 31; 31 = fin de mes). 0 = sin día fijo: se '
                  'factura cuando logística lo decida.')

    class Meta:
        verbose_name = 'cliente del servicio logístico'
        verbose_name_plural = 'clientes del servicio logístico'

    def __str__(self):
        return str(self.tercero)

    @property
    def tiene_credito(self):
        t = self.tercero
        return bool(t.dias_credito) or (t.limite_credito or D0) > 0

    @property
    def contrato_crm(self):
        """Contrato de servicio vigente hoy en CRM › Contratos (dentro de sus fechas)."""
        try:
            from ventas.models import ContratoServicio
        except ImportError:
            return None
        hoy = timezone.localdate()
        return ContratoServicio.objects.filter(tercero=self.tercero, estado__in=('VIGENTE', 'RENOVADO'),
                                               inicio__lte=hoy, fin__gte=hoy).order_by('-fin').first()

    @property
    def con_contrato(self):
        """v1.117.25: solo cuenta un contrato vigente en CRM › Contratos (ya no la casilla de la ficha logística), así
        el CRM y el operador logístico dicen lo mismo."""
        return self.contrato_crm is not None

    @property
    def habilitado(self):
        """v1.117.14: solo el cliente con contrato (contrato vigente en CRM › Contratos) pide recojos solo. El
        crédito ya no basta: sin contrato, el mensaje sigue el proceso regular (oportunidad en el CRM)."""
        return self.tercero.activo and self.con_contrato

    @property
    def direccion_recojo(self):
        return self.almacen_direccion or self.tercero.direccion


class RemitenteAutorizado(models.Model):
    """Correo o celular autorizado para pedir recojos: el remitente del mensaje es la llave."""
    TIPOS = [('CORREO', 'Correo'), ('CELULAR', 'Celular (WhatsApp)')]
    cliente = models.ForeignKey(ClienteLogistico, on_delete=models.CASCADE, related_name='autorizados')
    tipo = models.CharField(max_length=7, choices=TIPOS)
    valor = models.CharField('Correo o celular', max_length=150)
    clave = models.CharField(max_length=150, editable=False, db_index=True)

    class Meta:
        ordering = ['tipo', 'valor']
        unique_together = [('tipo', 'clave')]
        verbose_name = 'remitente autorizado'
        verbose_name_plural = 'remitentes autorizados'

    def __str__(self):
        return self.valor

    @staticmethod
    def normalizar(tipo, valor):
        return (valor or '').strip().lower() if tipo == 'CORREO' else clave_celular(valor)

    def save(self, *args, **kwargs):
        self.valor = (self.valor or '').strip()
        self.clave = self.normalizar(self.tipo, self.valor)
        super().save(*args, **kwargs)


class SolicitudRecojo(models.Model):
    ESTADOS = [('ASIGNADO', 'Asignado'), ('ATENDIDO', 'Atendido'), ('ANULADA', 'Anulada')]
    CANALES = [('CORREO', 'Correo'), ('WHATSAPP', 'WhatsApp'), ('CEIBAGO', 'Ceiba GO (portal del cliente)'),
               ('MANUAL', 'Registro manual')]
    numero = models.CharField('N°', max_length=20, editable=False)
    cliente = models.ForeignKey('core.Tercero', on_delete=models.PROTECT, related_name='solicitudes_recojo')
    canal = models.CharField(max_length=8, choices=CANALES, default='MANUAL')
    remitente = models.CharField('Remitente (correo o celular)', max_length=150, blank=True)
    asunto = models.CharField(max_length=200, blank=True)
    mensaje = models.TextField(blank=True)
    almacen = models.CharField('Almacén de origen', max_length=250, blank=True)
    almacen_ubigeo = models.CharField(max_length=6, blank=True)
    bultos = models.PositiveIntegerField('Bultos indicados', null=True, blank=True)
    contacto = models.CharField(max_length=120, blank=True)
    fecha_recojo = models.DateField('Fecha de recojo pedida', null=True, blank=True)
    referencia_externa = models.CharField('Referencia en Ceiba GO', max_length=40, blank=True,
                                          help_text='Usuario o código con que el cliente la pidió en Ceiba GO')
    avisos = models.TextField('Avisos del canal', blank=True,
                              help_text='Documentos o imágenes que llegaron por WhatsApp (se ven en el teléfono)')
    estado = models.CharField(max_length=8, choices=ESTADOS, default='ASIGNADO')
    operador = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='recojos_asignados', verbose_name='Operador de recojo')
    atendida_en = models.DateTimeField(null=True, blank=True)
    atendida_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='+')
    latitud = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitud = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    ruta = models.ForeignKey('RutaRecojo', on_delete=models.SET_NULL, null=True, blank=True, related_name='paradas',
                             verbose_name='Ruta de recojo')
    orden_ruta = models.PositiveSmallIntegerField('Orden en la ruta', default=0)
    # v1.117.18: lo que entra por correo o WhatsApp también queda en el CRM, como oportunidad ganada
    oportunidad = models.ForeignKey('ventas.Oportunidad', on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='solicitudes_recojo', editable=False,
                                    verbose_name='Oportunidad del CRM')
    # v1.117.31: el pedido llega con un formato (RECOJO / ENTREGA / GUIAS): cada RECOJO es una solicitud
    entregas = models.JSONField('Entregas del pedido', default=list, blank=True,
                                help_text='[{direccion, ubigeo, guias: [serie-número]}] como las pidió el cliente')
    pedido = models.CharField('Pedido', max_length=20, blank=True, editable=False,
                              help_text='Las solicitudes que llegaron en el mismo mensaje comparten este número')
    observaciones = models.TextField('Observaciones del pedido', blank=True,
                                     help_text='Lo que no cumple el formato: con observaciones no sale a ruta')
    creado = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-creado', '-id']
        verbose_name = 'solicitud de recojo'
        verbose_name_plural = 'solicitudes de recojo'

    def __str__(self):
        return self.numero or f'Solicitud {self.pk}'

    @property
    def observada(self):
        return bool(self.observaciones.strip())

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if not self.numero:
            self.numero = f'SR-{self.pk:06d}'
            type(self).objects.filter(pk=self.pk).update(numero=self.numero)


class RutaRecojo(models.Model):
    """v1.117.15: recorrido de un día para recoger en los almacenes de los clientes. La sugerencia agrupa las
    solicitudes por zona de Lima y Callao y las ordena por cercanía; logística la ajusta a mano y la asigna a un
    operador, que la ve en el celular con el botón de Google Maps."""
    ESTADOS = [('ARMANDO', 'Armando'), ('EN_CURSO', 'En curso'), ('CERRADA', 'Cerrada')]
    numero = models.CharField('N°', max_length=20, editable=False)
    fecha = models.DateField(default=timezone.localdate)
    zona = models.CharField(max_length=60, blank=True)
    operador = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='rutas_recojo', verbose_name='Operador de recojo')
    placa = models.CharField('Placa de la unidad', max_length=15, blank=True)
    conductor = models.ForeignKey('logistica.Conductor', on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='+', verbose_name='Conductor',
                                  help_text='Con la placa, va a la guía transportista del recojo')
    estado = models.CharField(max_length=8, choices=ESTADOS, default='ARMANDO')
    sugerida = models.BooleanField('Armada por la sugerencia', default=False, editable=False)
    despacho_en = models.DateTimeField('Confirmada para despacho el', null=True, blank=True)  # v1.117.59
    despacho_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='+', verbose_name='Confirmada para despacho por')
    creado = models.DateTimeField(default=timezone.now)
    creado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='+', editable=False)

    class Meta:
        ordering = ['-fecha', 'id']
        verbose_name = 'ruta de recojo'
        verbose_name_plural = 'rutas de recojo'

    def __str__(self):
        return f'{self.numero} · {self.zona}' if self.zona else self.numero

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if not self.numero:
            self.numero = f'RR-{self.pk:06d}'
            type(self).objects.filter(pk=self.pk).update(numero=self.numero)

    def paradas_en_orden(self):
        return self.paradas.select_related('cliente').order_by('orden_ruta', 'pk')


class OperadorRecojo(models.Model):
    """v1.117.16: de dónde sale cada operador de recojo. La ruta se programa desde su dirección: la sugerencia le da
    la zona más cercana a su casa y ordena las paradas saliendo de ahí."""
    usuario = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='operador_recojo')
    direccion = models.CharField('Dirección de partida', max_length=250, blank=True)
    ubigeo = models.CharField('Distrito (ubigeo)', max_length=6, blank=True)
    latitud = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitud = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    placa = models.CharField('Placa habitual', max_length=15, blank=True)
    activo = models.BooleanField('Sale a recoger', default=True,
                                 help_text='Desmarque si hoy no sale (vacaciones, descanso): la sugerencia no le da ruta')

    class Meta:
        verbose_name = 'operador de recojo'
        verbose_name_plural = 'operadores de recojo'

    def __str__(self):
        return self.usuario.get_full_name() or self.usuario.username


class Consolidado(models.Model):
    """Grupo de guías con el mismo departamento de destino (v1.117.25; antes, departamento y provincia): viaja con
    una guía remitente de la empresa que lleva todas las guías del grupo como documentos relacionados."""
    ESTADOS = [('ARMANDO', 'Agrupando'), ('CONFIRMADO', 'Confirmado por logística'),
               ('EMITIDO', 'Por entregar en la agencia'), ('EN_TRAYECTO', 'En trayecto'),
               ('EN_DESTINO', 'Recibido en destino'), ('CERRADO', 'Cerrado'), ('ANULADO', 'Anulado')]
    DOCS_TRANSPORTISTA = [('31', 'Guía de remisión transportista'), ('RECIBO', 'Recibo / ticket de la agencia')]
    numero = models.CharField('N°', max_length=20, editable=False)
    departamento = models.CharField(max_length=60)
    provincia = models.CharField(max_length=60)
    estado = models.CharField(max_length=11, choices=ESTADOS, default='ARMANDO')
    token = models.CharField(max_length=16, editable=False, unique=True)
    guia = models.OneToOneField('logistica.GuiaRemision', on_delete=models.PROTECT, null=True, blank=True,
                                related_name='consolidado', verbose_name='Guía remitente consolidada')
    agencia_destino = models.ForeignKey('core.Tercero', on_delete=models.PROTECT, null=True, blank=True,
                                        related_name='+', verbose_name='Agencia de destino')
    llegada_ubigeo = models.CharField('Ubigeo de llegada (agencia)', max_length=6, blank=True)
    llegada_direccion = models.CharField('Dirección de la agencia de destino', max_length=250, blank=True)
    # transporte tercero (bloque 5): su guía transportista o su recibo, por QR o foto
    transportista = models.ForeignKey('core.Tercero', on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='+', verbose_name='Transportista (proveedor)')
    doc_transportista_tipo = models.CharField('Documento del transportista', max_length=6, choices=DOCS_TRANSPORTISTA,
                                              blank=True)
    doc_transportista_numero = models.CharField('Serie-número', max_length=30, blank=True)
    doc_transportista_fecha = models.DateField('Fecha', null=True, blank=True)
    doc_transportista_peso = models.DecimalField('Peso (kg)', max_digits=12, decimal_places=2, null=True, blank=True)
    doc_transportista_bultos = models.PositiveIntegerField('Bultos', null=True, blank=True)
    doc_transportista_qr = models.TextField('Texto del QR', blank=True)
    # llegada a destino (bloque 6)
    confirmado_en = models.DateTimeField(null=True, blank=True)
    confirmado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='+')
    recibido_en = models.DateTimeField(null=True, blank=True)
    recibido_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='+')
    latitud = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitud = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    hoja_reparto = models.ForeignKey('distribucion.HojaReparto', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='+')
    operador_destino = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name='consolidados_destino', verbose_name='Operador de destino',
                                         help_text='Quien recibe el despacho en destino y entrega o guarda en custodia')
    # v1.117.24: ruta de destino planificada con la ruta de recojo: los operadores de recojo dejan la carga en la
    # agencia de embarque del transportista; viaja hasta la agencia de llegada, donde la recoge el operador de destino
    embarque_ubigeo = models.CharField('Ubigeo de la agencia de embarque', max_length=6, blank=True)
    embarque_direccion = models.CharField('Agencia de embarque (donde se deja la carga)', max_length=250, blank=True,
                                          help_text='Ahí termina la ruta de recojo: no hay almacén de Go')
    # v1.117.25: fecha de envío del departamento y entrega en la agencia (el operador de recojo, desde el celular,
    # con la foto de la guía de envío)
    fecha_envio = models.DateField('Fecha de envío', null=True, blank=True,
                                   help_text='Día en que los operadores de recojo dejan la carga en la agencia')
    embarcado_en = models.DateTimeField('Entregado en la agencia', null=True, blank=True)
    embarcado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='+', verbose_name='Entregó en la agencia')
    # v1.117.49: las sedes registradas de la agencia de envío (dónde se deja y a dónde llega)
    sede_embarque = models.ForeignKey('SedeAgencia', on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='+', verbose_name='Sede donde se deja')
    sede_llegada = models.ForeignKey('SedeAgencia', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='+', verbose_name='Sede de llegada')
    creado = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-creado', '-id']
        verbose_name = 'consolidado'
        verbose_name_plural = 'consolidados'

    def __str__(self):
        return f'{self.numero} · {self.destino}'

    @property
    def destino(self):
        return f'{self.provincia} ({self.departamento})' if self.provincia != self.departamento else self.departamento

    @property
    def qr_texto(self):
        """Lo que va en el QR de la hoja de despacho: el operador de destino lo escanea sin digitar."""
        return f'CEIBA-OL|CONSOLIDADO|{self.numero}|{self.token}'

    @property
    def abierto(self):
        return self.estado in ('ARMANDO', 'CONFIRMADO')

    @property
    def planificado(self):
        """v1.117.24: ya se sabe quién lo lleva, dónde se deja y a dónde llega."""
        return bool(self.transportista_id and self.embarque_direccion and self.llegada_direccion)

    def save(self, *args, **kwargs):
        if not self.token:
            self.token = secrets.token_hex(8).upper()
        super().save(*args, **kwargs)
        if not self.numero:
            self.numero = f'CL-{self.pk:06d}'
            type(self).objects.filter(pk=self.pk).update(numero=self.numero)


class GuiaCliente(models.Model):
    """Guía remitente que emitió el cliente (su mercadería): se carga sin digitar, del XML que llega por correo o del
    QR en el recojo, y es la unidad que cambia de estado hasta la entrega."""
    ORIGENES = [('XML', 'XML del correo'), ('PDF', 'PDF adjunto'), ('QR', 'Escaneo del QR'), ('LISTA', 'Elegida de la lista (QR ilegible)'),
                ('MANUAL', 'Registro manual')]
    cliente = models.ForeignKey('core.Tercero', on_delete=models.PROTECT, related_name='guias_logisticas')
    solicitud = models.ForeignKey(SolicitudRecojo, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='guias')
    emisor_ruc = models.CharField('RUC del emisor', max_length=11)
    emisor_nombre = models.CharField('Remitente', max_length=200, blank=True)
    tipo = models.CharField(max_length=2, default='09')
    serie = models.CharField(max_length=4)
    numero = models.CharField('Número', max_length=10)
    fecha_emision = models.DateField(null=True, blank=True)
    fecha_traslado = models.DateField(null=True, blank=True)
    motivo_traslado = models.CharField(max_length=2, blank=True)
    destinatario_tipo_doc = models.CharField(max_length=1, blank=True)
    destinatario_doc = models.CharField('Doc. del destinatario', max_length=15, blank=True)
    destinatario_nombre = models.CharField('Destinatario', max_length=200, blank=True)
    partida_ubigeo = models.CharField(max_length=6, blank=True)
    partida_direccion = models.CharField('Punto de partida', max_length=250, blank=True)
    llegada_ubigeo = models.CharField(max_length=6, blank=True)
    llegada_direccion = models.CharField('Punto de llegada', max_length=250, blank=True)
    departamento = models.CharField('Departamento de destino', max_length=60, blank=True)
    provincia = models.CharField('Provincia de destino', max_length=60, blank=True)
    bultos = models.PositiveIntegerField(default=0)
    peso = models.DecimalField('Peso bruto', max_digits=12, decimal_places=3, default=D0)
    unidad_peso = models.CharField(max_length=3, default='KGM')
    items = models.JSONField('Ítems', default=list, blank=True)
    origen_datos = models.CharField('Cargada desde', max_length=6, choices=ORIGENES, default='QR')
    qr_texto = models.TextField('Texto del QR', blank=True)
    entrega_direccion = models.CharField('Dirección de entrega (del pedido)', max_length=250, blank=True)
    # v1.117.59: lo que el operador recoge (varios tipos por guía) y el punto de llegada de su guía transportista
    cargas = models.JSONField('Carga recogida', default=list, blank=True,
                              help_text='[{"tipo": "CAJAS", "cantidad": 3}, …]: tipos de TIPOS_CARGA')
    grt_llegada_ubigeo = models.CharField('Ubigeo de llegada de la guía transportista', max_length=6, blank=True)
    grt_llegada_direccion = models.CharField('Llegada de la guía transportista', max_length=250, blank=True,
                                             help_text='Vacío: la de la guía del cliente')
    grt_llegada_confirmada_en = models.DateTimeField('Llegada confirmada el', null=True, blank=True)
    grt_llegada_confirmada_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                                   blank=True, related_name='+',
                                                   verbose_name='Llegada confirmada por')
    # v1.117.59: el operador finaliza su ruta y la confirma para despacho: recién entonces viaja en la guía remitente
    despacho_listo_en = models.DateTimeField('Confirmada para despacho el', null=True, blank=True)
    despacho_listo_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                           blank=True, related_name='+', verbose_name='Confirmada para despacho por')
    guia_transportista = models.ForeignKey('logistica.GuiaRemision', on_delete=models.SET_NULL, null=True,
                                           blank=True, related_name='guias_cliente_recojo',
                                           verbose_name='Guía transportista del recojo')
    datos_completos = models.BooleanField(default=True,
                                          help_text='No: el QR no trajo los datos (falta el XML o la lectura de SUNAT)')
    estado = models.ForeignKey(EstadoLogistico, on_delete=models.PROTECT, related_name='+')
    estado_desde = models.DateTimeField(default=timezone.now)
    consolidado = models.ForeignKey(Consolidado, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='guias')
    operador_destino = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                         blank=True, related_name='guias_destino',
                                         verbose_name='Operador de destino',
                                         help_text='v1.117.23: se define al planificar el recojo')
    ultimo_tramo = models.ForeignKey('logistica.GuiaRemision', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='guias_cliente', verbose_name='Guía del último tramo')
    recogida_en = models.DateTimeField(null=True, blank=True)
    recogida_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='+')
    recojo_latitud = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    recojo_longitud = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    # entrega final (bloque 7)
    entregado_en = models.DateTimeField(null=True, blank=True)
    entregado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='+')
    receptor_nombre = models.CharField('Recibió', max_length=120, blank=True)
    receptor_dni = models.CharField('DNI de quien recibe', max_length=15, blank=True)
    firma = models.TextField('Firma en pantalla', blank=True, help_text='Imagen PNG en base64')
    entrega_latitud = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    entrega_longitud = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    creado = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-creado', '-id']
        unique_together = [('emisor_ruc', 'tipo', 'serie', 'numero')]
        verbose_name = 'guía del cliente'
        verbose_name_plural = 'guías de los clientes'

    def __str__(self):
        return f'{self.serie}-{self.numero} · {self.emisor_nombre or self.emisor_ruc}'

    @property
    def numero_completo(self):
        return f'{self.serie}-{self.numero}'

    @property
    def sin_guia(self):
        """v1.117.45: carga recogida sin guía del cliente (SG-n), pendiente de amarrar su guía."""
        return self.tipo == 'SG'

    @property
    def destino(self):
        if not self.departamento:
            return ''
        return f'{self.provincia} ({self.departamento})' if self.provincia and self.provincia != self.departamento \
            else self.departamento

    def poner_destino(self):
        """Departamento y provincia de destino desde el ubigeo de llegada (catálogo INEI)."""
        from core import ubigeo
        fila = ubigeo.tabla().get(self.llegada_ubigeo or '')
        if fila:
            self.departamento, self.provincia = fila[0].upper(), fila[1].upper()

    @property
    def llegada_grt(self):
        """v1.117.59: (ubigeo, dirección) de llegada de su guía transportista: la confirmada o editada por el
        operador o administración, o la de la guía del cliente."""
        return (self.grt_llegada_ubigeo or self.llegada_ubigeo or '',
                self.grt_llegada_direccion or self.llegada_direccion or '')

    @property
    def llegada_grt_confirmada(self):
        return self.grt_llegada_confirmada_en is not None

    @property
    def texto_cargas(self):
        """«3 cajas · 2 sacos / paquetes» (v1.117.59)."""
        nombres = dict(TIPOS_CARGA)
        return ' · '.join(f'{c.get("cantidad")} {nombres.get(c.get("tipo"), c.get("tipo", "")).lower()}'
                          for c in self.cargas or [])


class BitacoraEstado(models.Model):
    """Cada cambio de estado (de la guía del cliente o de la solicitud): quién, cuándo y cuánto estuvo en el anterior
    (como el wf_recojo de applikalo)."""
    ORIGENES = [('ESCANEO', 'Escaneo del QR'), ('FOTO', 'Foto'), ('LISTA', 'Elegida de la lista'),
                ('PANTALLA', 'Acción en pantalla'), ('SISTEMA', 'Automático'), ('CANAL', 'Mensaje del cliente')]
    guia = models.ForeignKey(GuiaCliente, on_delete=models.CASCADE, null=True, blank=True, related_name='bitacora')
    solicitud = models.ForeignKey(SolicitudRecojo, on_delete=models.CASCADE, null=True, blank=True,
                                  related_name='bitacora')
    de = models.CharField('Estado anterior', max_length=60, blank=True)
    a = models.CharField('Estado nuevo', max_length=60)
    estado = models.ForeignKey(EstadoLogistico, on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='+')
    fecha = models.DateTimeField(default=timezone.now)
    segundos_anterior = models.PositiveBigIntegerField('Tiempo en el estado anterior (s)', null=True, blank=True)
    origen = models.CharField(max_length=8, choices=ORIGENES, default='SISTEMA')
    detalle = models.CharField(max_length=250, blank=True)
    latitud = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitud = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)

    class Meta:
        ordering = ['fecha', 'id']
        verbose_name = 'cambio de estado'
        verbose_name_plural = 'bitácora de estados'

    def __str__(self):
        return f'{self.de or "—"} → {self.a}'

    @property
    def tiempo_anterior(self):
        """'2 d 3 h', '45 min'… o '' si es el primero."""
        s = self.segundos_anterior
        if s is None:
            return ''
        d, resto = divmod(s, 86400)
        h, resto = divmod(resto, 3600)
        m = resto // 60
        if d:
            return f'{d} d {h} h'
        if h:
            return f'{h} h {m} min'
        return f'{m} min' if m else 'menos de 1 min'


class RegistroCeibaGO(models.Model):
    """Lo que Ceiba GO manda a su cola de sincronización (venta, guía, CxC, almacén, costo, cobranza, baja, cierre).
    Se guarda tal cual llega para revisarlo; todavía no genera asientos ni comprobantes en el ERP."""
    TIPOS = [('venta', 'Venta (comprobante)'), ('gre', 'Guía de remisión'), ('cxc', 'Cuenta por cobrar'),
             ('almacen', 'Movimiento de almacén'), ('costo', 'Centro de costo del flete'), ('cobranza', 'Cobranza'),
             ('baja', 'Anulación / baja'), ('cierre', 'Conciliación de cierre')]
    tipo = models.CharField(max_length=9, choices=TIPOS)
    pedido = models.CharField('Pedido de Ceiba GO', max_length=40, blank=True, db_index=True)
    payload = models.JSONField('Datos recibidos')
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='+', verbose_name='Clave de API de')
    recibido = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-recibido', '-id']
        verbose_name = 'registro recibido de Ceiba GO'
        verbose_name_plural = 'registros recibidos de Ceiba GO'

    def __str__(self):
        return f'{self.get_tipo_display()} · {self.pedido or "sin pedido"}'


class AgenciaEnvio(models.Model):
    """v1.117.49: agencia de envío (Shalom, Marvisur, …) con la que viaja el despacho. Es un proveedor (su RUC va en la
    guía remitente como transportista) y tiene sedes: donde los operadores de recojo dejan la carga (casi siempre en
    La Victoria) y donde llega en cada destino."""
    tercero = models.OneToOneField('core.Tercero', on_delete=models.PROTECT, related_name='agencia_envio',
                                   verbose_name='Empresa (RUC)')
    nombre = models.CharField('Nombre comercial', max_length=120, blank=True)
    telefono = models.CharField('Teléfono', max_length=50, blank=True)
    activa = models.BooleanField(default=True)
    creado = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['nombre', 'id']
        verbose_name = 'agencia de envío'
        verbose_name_plural = 'agencias de envío'

    def __str__(self):
        return self.nombre or self.tercero.nombre


class SedeAgencia(models.Model):
    """v1.117.49: un local de la agencia de envío: aquí se deja la carga (embarque) o aquí llega (llegada), o ambos."""
    agencia = models.ForeignKey(AgenciaEnvio, on_delete=models.CASCADE, related_name='sedes')
    nombre = models.CharField('Sede', max_length=80, help_text='Por ejemplo: La Victoria - Av. Luna Pizarro')
    direccion = models.CharField('Dirección', max_length=250)
    ubigeo = models.CharField(max_length=6)
    departamento = models.CharField(max_length=60, blank=True, editable=False)
    provincia = models.CharField(max_length=60, blank=True, editable=False)
    distrito = models.CharField(max_length=60, blank=True, editable=False)
    embarque = models.BooleanField('Se deja la carga aquí', default=False)
    llegada = models.BooleanField('Llega carga aquí', default=False)
    telefono = models.CharField('Teléfono', max_length=50, blank=True)
    activa = models.BooleanField(default=True)

    class Meta:
        ordering = ['agencia', 'departamento', 'provincia', 'nombre', 'id']
        verbose_name = 'sede de agencia'
        verbose_name_plural = 'sedes de agencia'

    def __str__(self):
        return f'{self.agencia} · {self.nombre}'

    @property
    def lugar(self):
        partes = [self.distrito, self.provincia if self.provincia != self.distrito else '', self.departamento
                  if self.departamento not in (self.provincia, '') else '']
        return ' - '.join(p for p in partes if p)

    def save(self, *args, **kwargs):
        from core import ubigeo
        fila = ubigeo.tabla().get(self.ubigeo or '')
        if fila:
            self.departamento, self.provincia, self.distrito = (f.upper() for f in fila)
        super().save(*args, **kwargs)


class OperadorDestino(models.Model):
    """v1.117.23: quién recibe en cada destino. No hay almacén de Go: la carga sale del recojo con la agencia o el
    transportista y, al llegar, el operador de destino la entrega o la guarda en custodia en su casa. Al cargar la guía
    se le propone el operador de su provincia (o el de todo el departamento) y logística lo cambia al planificar."""
    departamento = models.CharField(max_length=60, help_text='En mayúsculas, como sale del ubigeo: AREQUIPA')
    provincia = models.CharField(max_length=60, blank=True, help_text='Vacía = todo el departamento')
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='destinos_operador',
                                verbose_name='Operador')
    direccion = models.CharField('Dirección donde guarda (custodia)', max_length=250, blank=True)
    activo = models.BooleanField(default=True)

    class Meta:
        ordering = ['departamento', 'provincia', 'id']
        verbose_name = 'operador de destino'
        verbose_name_plural = 'operadores de destino'

    def __str__(self):
        lugar = f'{self.provincia} ({self.departamento})' if self.provincia else self.departamento
        return f'{lugar}: {self.usuario.get_full_name() or self.usuario.username}'

    @classmethod
    def para(cls, departamento, provincia=''):
        """El operador de la provincia o, si no hay, el de todo el departamento (o None)."""
        if not departamento:
            return None
        qs = cls.objects.filter(activo=True, departamento=departamento.upper(), usuario__is_active=True)
        fila = qs.filter(provincia=(provincia or '').upper()).first() if provincia else None
        fila = fila or qs.filter(provincia='').first()
        return fila.usuario if fila else None


class FacturaAcumulada(models.Model):
    """v1.117.23: factura de lo acumulado de un cliente a una fecha de corte: junta sus cotizaciones aprobadas aún sin
    facturar en un solo comprobante (queda registrado; se envía a SUNAT desde Ventas)."""
    venta = models.OneToOneField('ventas.Venta', on_delete=models.CASCADE, related_name='acumulado_logistico')
    cliente = models.ForeignKey('core.Tercero', on_delete=models.PROTECT, related_name='+')
    corte = models.DateField('Fecha de corte')
    cotizaciones = models.ManyToManyField('ventas.Cotizacion', related_name='facturas_acumuladas')
    creado = models.DateTimeField(auto_now_add=True)
    creado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='+', editable=False)

    class Meta:
        ordering = ['-corte', '-id']
        verbose_name = 'factura de lo acumulado'
        verbose_name_plural = 'facturas de lo acumulado'

    def __str__(self):
        return f'{self.venta} · corte {self.corte:%d/%m/%Y}'
