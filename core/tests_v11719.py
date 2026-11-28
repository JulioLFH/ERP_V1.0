"""v1.117.19: la auditoría no impide borrar un registro que arrastra a otros (p. ej. una oportunidad con sus
actividades): si el registro relacionado ya se borró en el mismo paso, se anota su identificador."""
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from core.models import Bitacora
from ventas.models import ActividadCRM, CambioEtapa, Oportunidad


class BorradoEnCascadaTest(TestCase):
    def test_borrar_oportunidad_con_actividades(self):
        u = User.objects.create_user('vendedor', password='x')
        o = Oportunidad.objects.create(nombre='Pedido de prueba', etapa='GANADA', responsable=u)
        CambioEtapa.objects.create(oportunidad=o, de='', a='GANADA')
        ActividadCRM.objects.create(oportunidad=o, tipo='CORREO', fecha=timezone.localdate(),
                                    descripcion='Responder hoy', responsable=u, usuario=u)
        o.delete()
        self.assertFalse(Oportunidad.objects.exists())
        self.assertFalse(ActividadCRM.objects.exists())
        borradas = Bitacora.objects.filter(accion='ELIMINAR').values_list('modelo', flat=True)
        self.assertIn('ventas.Oportunidad', borradas)
        self.assertIn('ventas.ActividadCRM', borradas)

    def test_borrar_en_lote_oportunidades_con_actividades(self):
        for n in range(3):
            o = Oportunidad.objects.create(nombre=f'Pedido {n}', etapa='PROSPECTO')
            ActividadCRM.objects.create(oportunidad=o, tipo='LLAMADA', fecha=timezone.localdate(), descripcion='x')
        Oportunidad.objects.all().delete()
        self.assertFalse(ActividadCRM.objects.exists())
        self.assertEqual(Bitacora.objects.filter(accion='ELIMINAR', modelo='ventas.ActividadCRM').count(), 3)
