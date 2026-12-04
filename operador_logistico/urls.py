from django.urls import path

from . import views, views_movil

app_name = 'operador_logistico'

urlpatterns = [
    path('', views.tablero, name='tablero'),
    path('solicitudes/', views.solicitudes, name='solicitudes'),
    path('solicitudes/nueva/', views.solicitud_nueva, name='solicitud_nueva'),
    path('solicitudes/formato/', views.formato_pedido, name='formato_pedido'),
    path('solicitudes/formato/plantilla.xlsx', views.plantilla_pedido, name='plantilla_pedido'),
    path('solicitudes/<int:pk>/', views.solicitud, name='solicitud'),
    path('rutas/', views.rutas, name='rutas'),
    path('rutas/<int:pk>/hoja/', views.ruta_hoja, name='ruta_hoja'),
    path('rutas/operadores/', views.operadores_recojo, name='operadores_recojo'),
    path('destinos/operadores/', views.operadores_destino, name='operadores_destino'),
    path('destinos/agencias/', views.agencias, name='agencias'),
    path('facturacion/', views.facturacion, name='facturacion'),
    path('guias/', views.guias, name='guias'),
    path('guias/<int:pk>/', views.guia, name='guia'),
    path('planificacion/', views.planificacion, name='planificacion'),
    path('consolidados/', views.consolidados, name='consolidados'),
    path('consolidados/<int:pk>/', views.consolidado, name='consolidado'),
    path('consolidados/<int:pk>/hoja/', views.hoja_despacho, name='hoja_despacho'),
    path('bitacora/', views.bitacora, name='bitacora'),
    path('recibido-ceibago/', views.recibido_ceibago, name='recibido_ceibago'),
    path('costos/', views.costos, name='costos'),
    path('clientes/', views.clientes, name='clientes'),
    path('clientes/<int:pk>/', views.cliente, name='cliente'),
    path('estados/', views.estados, name='estados'),
    path('configuracion/', views.configuracion, name='configuracion'),
    # app del operador (celular)
    path('celular/', views_movil.movil, name='movil'),
    path('celular/pendientes/', views_movil.pendientes, name='movil_pendientes'),
    path('celular/verificar/', views_movil.verificar, name='movil_verificar'),
    path('celular/mi-salida/', views_movil.mi_salida, name='movil_salida'),
    path('celular/registrar/', views_movil.registrar, name='movil_registrar'),
    path('celular/terminar-recojo/', views_movil.terminar_recojo, name='movil_terminar'),
    path('celular/quitar-guia/', views_movil.quitar_guia, name='movil_quitar'),
    path('celular/despacho/', views_movil.despacho, name='movil_despacho'),  # v1.117.59
    path('celular/emitir-guia-remitente/', views_movil.emitir_grr, name='movil_emitir_grr'),
]
