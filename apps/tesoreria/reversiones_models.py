from django.conf import settings
from django.db import models
from django.db.models import F, Q

from apps.core.models import TimeStampedModel


class ReversionAbono(TimeStampedModel):
    class Estados(models.TextChoices):
        PENDIENTE = "PENDIENTE", "Pendiente"
        APROBADA = "APROBADA", "Autorizada"
        RECHAZADA = "RECHAZADA", "Rechazada"

    abono = models.ForeignKey("tesoreria.Abono", on_delete=models.PROTECT, related_name="reversiones")
    reemplazo = models.OneToOneField("tesoreria.Abono", on_delete=models.PROTECT, related_name="corrige_reversion", null=True)
    clave = models.UUIDField(unique=True, editable=False)
    estado = models.CharField(max_length=10, choices=Estados.choices, default=Estados.PENDIENTE)
    solicitante = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    motivo = models.CharField(max_length=500)
    revisor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True)
    motivo_resolucion = models.CharField(max_length=500, blank=True)
    resuelta_en = models.DateTimeField(null=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["abono"], condition=Q(estado__in=["PENDIENTE", "APROBADA"]), name="reversion_abono_activa_unica"),
            models.CheckConstraint(condition=~Q(solicitante=F("revisor")), name="reversion_abono_segunda_persona"),
            models.CheckConstraint(
                condition=Q(estado="PENDIENTE", revisor__isnull=True, resuelta_en__isnull=True, motivo_resolucion="")
                | (Q(estado__in=["APROBADA", "RECHAZADA"], revisor__isnull=False, resuelta_en__isnull=False)
                   & ~Q(motivo_resolucion="")),
                name="reversion_abono_resolucion_completa",
            ),
            models.CheckConstraint(
                condition=Q(reemplazo__isnull=True) | (Q(estado="APROBADA") & ~Q(abono=F("reemplazo"))),
                name="reversion_abono_reemplazo_valido",
            ),
        ]
