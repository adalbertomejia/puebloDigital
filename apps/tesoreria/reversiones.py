"""Reversiones de captura de Delegación y compensación de su custodia."""
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core.autorizacion import responsabilidades_activas
from .models import Abono, FondoRecurso, MovimientoRecurso, ObligacionCiudadano, ReversionAbono


def comites_revision(usuario):
    return [
        r.comite.pk for r in responsabilidades_activas(usuario)
        if r.operacion_comunitaria and r.rol == "PRESIDENTE"
    ]


def puede_solicitar(usuario, abono):
    return abono.monto is not None and abono.monto > 0 and any(
        r.operacion_comunitaria and r.rol == "SECRETARIO" and r.comite.pk == abono.obligacion.concepto.comite_id
        for r in responsabilidades_activas(usuario)
    )


def puede_resolver(usuario, solicitud):
    return (
        solicitud.solicitante_id != usuario.pk
        and solicitud.abono.obligacion.concepto.comite_id in comites_revision(usuario)
    )


def corte_pendiente(abono):
    movimiento = getattr(abono, "movimiento_recurso", None)
    if movimiento:
        return movimiento.fondo.cortes.filter(estado="EN_REVISION").first()
    return None


def motivo_valido(motivo):
    motivo = motivo.strip()
    if not motivo or len(motivo) > 500:
        raise ValidationError("Escribe un motivo de hasta 500 caracteres.")
    return motivo


@transaction.atomic
def solicitar(*, usuario, abono, motivo, clave):
    ObligacionCiudadano.objects.select_for_update().get(pk=abono.obligacion_id)
    abono = Abono.objects.select_related("obligacion__concepto").get(pk=abono.pk)
    if not puede_solicitar(usuario, abono):
        raise PermissionDenied
    motivo = motivo_valido(motivo)
    anterior = ReversionAbono.objects.filter(clave=clave).first()
    if anterior:
        if (anterior.abono_id, anterior.solicitante_id, anterior.motivo) != (abono.pk, usuario.pk, motivo):
            raise ValidationError("La referencia corresponde a otra solicitud.")
        return anterior
    if abono.reversiones.filter(estado__in=["PENDIENTE", "APROBADA"]).exists():
        raise ValidationError("Este recibo ya tiene una solicitud pendiente o una reversión autorizada.")
    try:
        with transaction.atomic():
            return ReversionAbono.objects.create(abono=abono, solicitante=usuario, motivo=motivo, clave=clave)
    except IntegrityError:
        if ReversionAbono.objects.filter(clave=clave).exists():
            raise ValidationError("La referencia corresponde a otra solicitud.")
        raise


@transaction.atomic
def resolver(*, usuario, solicitud, decision, motivo):
    original = MovimientoRecurso.objects.filter(abono_id=solicitud.abono_id).first()
    if original:
        FondoRecurso.objects.select_for_update().get(pk=original.fondo_id)
    obligacion = ObligacionCiudadano.objects.select_for_update().get(pk=solicitud.abono.obligacion_id)
    solicitud = ReversionAbono.objects.select_for_update().select_related("abono__obligacion__concepto").get(pk=solicitud.pk)
    if not puede_resolver(usuario, solicitud):
        raise PermissionDenied
    if decision not in (ReversionAbono.Estados.APROBADA, ReversionAbono.Estados.RECHAZADA):
        raise ValidationError("Selecciona una decisión válida.")
    motivo = motivo_valido(motivo)
    if solicitud.estado != ReversionAbono.Estados.PENDIENTE:
        if (solicitud.estado, solicitud.revisor_id, solicitud.motivo_resolucion) == (decision, usuario.pk, motivo):
            return solicitud
        raise ValidationError("La solicitud ya tiene una decisión registrada.")
    ahora = timezone.now()
    if decision == ReversionAbono.Estados.APROBADA and original:
        if corte_pendiente(solicitud.abono):
            raise ValidationError("Devuelve el corte en revisión antes de autorizar la reversión.")
        MovimientoRecurso.objects.create(
            fondo_id=original.fondo_id, tipo=MovimientoRecurso.Tipos.REVERSION, revierte=original,
            medio=original.medio, monto=original.monto, fecha=timezone.localdate(ahora),
            descripcion=f"Reversión de {solicitud.abono.folio_recibo}", evidencia=f"Solicitud de reversión {solicitud.pk}",
            registrado_por=usuario, clave_operacion=uuid4(),
        )
    solicitud.estado = decision
    solicitud.revisor = usuario
    solicitud.motivo_resolucion = motivo
    solicitud.resuelta_en = ahora
    solicitud.save(update_fields=["estado", "revisor", "motivo_resolucion", "resuelta_en", "updated_at"])
    if decision == ReversionAbono.Estados.APROBADA:
        obligacion.actualizar_estado_por_abonos()
    return solicitud
