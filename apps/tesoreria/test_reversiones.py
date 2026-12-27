from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.comites.models import Comite
from apps.comites.test_helpers import asignar_cargo
from apps.core.models import Ciudadano
from . import balances, recursos, reversiones
from .models import ConceptoTesoreria, MovimientoRecurso, ObligacionCiudadano, ReversionAbono


class ReversionAbonoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.comite = Comite.objects.create(nombre="Delegación", tipo="DELEGACION")
        cls.secretaria = get_user_model().objects.create_user("secretaria-reversion")
        cls.delegado = get_user_model().objects.create_user("delegado-reversion")
        asignar_cargo(user=cls.secretaria, comite=cls.comite, rol="SECRETARIO")
        asignar_cargo(user=cls.delegado, comite=cls.comite, rol="PRESIDENTE")
        cls.hoy = timezone.localdate()
        ciudadano = Ciudadano.objects.create(nombre="Prueba", apellido_paterno="Piloto")
        concepto = ConceptoTesoreria.objects.create(
            concepto="Aportación", comite=cls.comite, naturaleza="PAGO", monto_individual=100, fecha=cls.hoy,
        )
        cls.obligacion = ObligacionCiudadano.objects.create(concepto=concepto, ciudadano=ciudadano, monto_asignado=100)
        cls.fondo = recursos.abrir_fondo(
            usuario=cls.secretaria, comite=cls.comite, manzana=None, nombre="Caja piloto",
            categoria="OPERACION", fecha_apertura=cls.hoy-timedelta(days=2), inicial_efectivo=50,
            inicial_transferencia=0, evidencia_apertura="Conteo de prueba",
        )

    def abonar(self, **kwargs):
        datos = dict(usuario=self.secretaria, fondo=self.fondo, medio="EFECTIVO", clave_operacion=uuid4())
        datos.update(kwargs)
        return self.obligacion.acreditar(100, **datos)

    def solicitar(self, abono, **kwargs):
        datos = dict(usuario=self.secretaria, abono=abono, motivo="Error de captura", clave=uuid4())
        datos.update(kwargs)
        return reversiones.solicitar(**datos)

    def resolver(self, solicitud, **kwargs):
        datos = dict(usuario=self.delegado, solicitud=solicitud, decision="APROBADA", motivo="Comprobante revisado")
        datos.update(kwargs)
        return reversiones.resolver(**datos)

    def corte(self):
        return recursos.enviar_corte(
            usuario=self.secretaria, fondo=self.fondo, contado=150, aclaracion="",
            evidencia_conteo="Conteo de prueba", clave_operacion=uuid4(), version=recursos.version_corte(self.fondo),
        )

    def test_reintentos_recibo_reemplazo_y_correccion_de_medio(self):
        abono = self.abonar()
        self.client.force_login(self.secretaria)
        recibo = reverse("recibo_abono", args=[abono.folio_recibo])
        self.assertContains(self.client.get(recibo), "Solicitar reversión")
        datos = {"motivo": "Era transferencia", "clave": str(uuid4())}
        solicitar = reverse("solicitar_reversion", args=[abono.pk])
        for _ in range(2):
            self.assertRedirects(self.client.post(solicitar, datos), recibo)
        solicitud = ReversionAbono.objects.get()
        self.assertEqual(self.obligacion.saldo_pendiente, 0)
        self.assertEqual(recursos.resumen_fondo(self.fondo)["efectivo"], 150)
        resolver = reverse("resolver_reversion", args=[solicitud.pk])
        self.assertEqual(self.client.post(resolver, {}).status_code, 404)
        self.client.force_login(self.delegado)
        self.assertContains(self.client.get(reverse("reversiones_pendientes")), abono.folio_recibo)
        for _ in range(2):
            self.assertRedirects(self.client.post(resolver, {"decision": "APROBADA", "motivo": "Cotejado"}), recibo)
        self.obligacion.refresh_from_db()
        self.assertEqual(self.obligacion.estado, "PENDIENTE")
        self.assertEqual(self.obligacion.saldo_pendiente, 100)
        self.assertEqual(MovimientoRecurso.objects.filter(revierte=abono.movimiento_recurso).count(), 1)
        self.assertEqual(recursos.resumen_fondo(self.fondo)["efectivo"], 50)
        self.assertContains(self.client.get(recibo), "Revertido")

        self.client.force_login(self.secretaria)
        self.assertContains(self.client.get(recibo), "Registrar abono correcto")
        reemplazar = reverse("acreditar_obligacion", args=[self.obligacion.pk])
        pago_correcto = {
            "monto": "80", "fecha": str(self.hoy), "clave_recurso": str(uuid4()), "fondo_recurso": self.fondo.pk,
            "medio_recurso": "TRANSFERENCIA", "referencia": "Depósito verificado", "reversion": solicitud.pk,
        }
        for _ in range(2):
            self.assertEqual(self.client.post(reemplazar, pago_correcto).status_code, 302)
        solicitud.refresh_from_db()
        self.assertContains(self.client.get(recibo), solicitud.reemplazo.folio_recibo)
        self.assertEqual(self.obligacion.saldo_pendiente, 20)
        self.assertEqual(recursos.resumen_fondo(self.fondo)["transferencia"], 80)
        self.assertEqual(self.obligacion.abonos.count(), 2)

    def test_revertir_duplicado_conserva_el_pago_legitimo(self):
        def registrar():
            return self.obligacion.acreditar(
                50, usuario=self.secretaria, fondo=self.fondo, medio="EFECTIVO",
                referencia="Mismo comprobante", clave_operacion=uuid4(),
            )

        correcto = registrar()
        duplicado = registrar()
        self.resolver(self.solicitar(duplicado))
        self.assertEqual(self.obligacion.abonos.vigentes().get(), correcto)
        self.assertEqual(self.obligacion.saldo_pendiente, 50)
        self.assertEqual(recursos.resumen_fondo(self.fondo)["efectivo"], 100)
        datos = balances.datos_balance(self.secretaria, {"desde": self.hoy, "hasta": self.hoy})
        self.assertEqual(datos["recaudacion"]["conocido"], 100)
        self.assertEqual(datos["reversiones"]["conocido"], 50)
        self.assertEqual(datos["recaudacion_neta"], 50)

    def test_rechazo_y_reenvio_abono_historico_sin_fondo_cancelado(self):
        abono = self.obligacion.acreditar(100, fecha=self.hoy-timedelta(days=1))
        self.obligacion.estado = "CANCELADO"
        self.obligacion.save(update_fields=["estado"])
        solicitud = self.solicitar(abono)
        self.resolver(solicitud, decision="RECHAZADA")
        self.assertEqual(self.obligacion.saldo_pendiente, 0)
        solicitud = self.solicitar(abono)
        self.resolver(solicitud)
        self.obligacion.refresh_from_db()
        self.assertEqual(self.obligacion.estado, "CANCELADO")
        self.assertEqual(self.obligacion.saldo_pendiente, 100)
        self.assertFalse(MovimientoRecurso.objects.exists())
        datos = balances.datos_balance(self.secretaria, {"desde": self.hoy, "hasta": self.hoy})
        self.assertEqual(datos["recaudacion_neta"], Decimal("-100"))
        anterior = self.hoy-timedelta(days=1)
        datos = balances.datos_balance(self.secretaria, {"desde": anterior, "hasta": anterior})
        self.assertEqual(datos["recaudacion"]["conocido"], 100)

    def test_corte_en_revision_debe_devolverse_y_confirmado_conserva_evidencia(self):
        abono = self.abonar()
        corte = self.corte()
        solicitud = self.solicitar(abono)
        with self.assertRaisesMessage(ValidationError, "Devuelve el corte"):
            self.resolver(solicitud)
        solicitud.refresh_from_db()
        self.assertEqual(solicitud.estado, "PENDIENTE")
        self.assertEqual(recursos.resumen_fondo(self.fondo)["efectivo"], 150)

        recursos.revisar_corte(usuario=self.delegado, corte=corte, accion="DEVOLVER", motivo="Revisar el cobro")
        corte = recursos.enviar_corte(
            usuario=self.secretaria, fondo=self.fondo, contado=150, aclaracion="Se verificó el conteo",
            evidencia_conteo="Acta", clave_operacion=uuid4(), version=recursos.version_corte(self.fondo),
        )
        recursos.revisar_corte(usuario=self.delegado, corte=corte, accion="CONFIRMAR", motivo="Conteo coincide")
        with patch.object(ObligacionCiudadano, "actualizar_estado_por_abonos", side_effect=RuntimeError("Fallo sintético")):
            with self.assertRaises(RuntimeError):
                self.resolver(solicitud)
        solicitud.refresh_from_db()
        self.assertEqual(solicitud.estado, "PENDIENTE")
        self.assertFalse(MovimientoRecurso.objects.filter(tipo="REVERSION").exists())

        self.resolver(solicitud)
        corte.refresh_from_db()
        self.assertEqual(corte.esperado, 150)
        self.assertEqual(corte.huella, recursos.huella(corte.manifiesto))
        siguiente = recursos.manifiesto_corte(self.fondo)
        self.assertEqual(Decimal(siguiente["esperado"]), 50)
        self.assertEqual(Decimal(siguiente["salidas_efectivo"]), 0)
        self.assertEqual(Decimal(siguiente["reversiones_efectivo"]), 100)
        self.assertEqual(siguiente["movimientos"][0]["corte_original"], corte.folio)

    def test_otros_cargos_y_administracion_tecnica_no_resuelven(self):
        abono = self.abonar()
        solicitud = self.solicitar(abono)
        externo = get_user_model().objects.create_user("secretario-externo")
        otro_comite = Comite.objects.create(nombre="Otro comité", tipo="FERIA")
        asignar_cargo(user=externo, comite=otro_comite, rol="SECRETARIO")
        tecnico = get_user_model().objects.create_superuser("admin-reversion")
        for usuario in (externo, tecnico, self.delegado):
            with self.assertRaises(PermissionDenied):
                self.solicitar(abono, usuario=usuario)
        for usuario in (externo, tecnico, self.secretaria):
            with self.assertRaises(PermissionDenied):
                self.resolver(solicitud, usuario=usuario)
        self.delegado.perfiles_app.all().update(activo=False)
        with self.assertRaises(PermissionDenied):
            self.resolver(solicitud)
