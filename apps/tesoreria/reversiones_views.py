import uuid

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from . import reversiones
from .autorizacion import acceso_financiero_requerido, limitar_finanzas
from .models import Abono, ReversionAbono


class SolicitudForm(forms.Form):
    clave = forms.UUIDField(widget=forms.HiddenInput, initial=uuid.uuid4)
    motivo = forms.CharField(label="Motivo de la solicitud", max_length=500, widget=forms.Textarea(attrs={"rows": 3}))


class ResolucionForm(forms.Form):
    decision = forms.ChoiceField(choices=[("APROBADA", "Autorizar reversión"), ("RECHAZADA", "Rechazar solicitud")], label="Decisión")
    motivo = forms.CharField(label="Motivo de la decisión", max_length=500, widget=forms.Textarea(attrs={"rows": 3}))


def contexto_recibo(usuario, abono):
    historial = list(abono.reversiones.select_related("solicitante", "revisor", "reemplazo"))
    activa = next((r for r in historial if r.estado != "RECHAZADA"), None)
    solicita = reversiones.puede_solicitar(usuario, abono)
    resuelve = activa and activa.estado == "PENDIENTE" and reversiones.puede_resolver(usuario, activa)
    mostrar_impacto = (solicita and activa is None) or resuelve
    obligacion = abono.obligacion
    saldo_antes = saldo_despues = None
    if mostrar_impacto and obligacion.monto_asignado is not None and not obligacion.abonos.vigentes().filter(monto__isnull=True).exists():
        abonado = obligacion.total_abonado
        saldo_antes = max(obligacion.monto_asignado - abonado, 0)
        saldo_despues = max(obligacion.monto_asignado - abonado + abono.monto, 0)
    return {
        "saldo_antes_reversion": saldo_antes, "saldo_despues_reversion": saldo_despues,
        "solicitudes": historial, "reversion_activa": activa,
        "form_solicitud": SolicitudForm() if solicita and activa is None else None,
        "form_resolucion": ResolucionForm() if resuelve else None,
        "corte_bloqueante": reversiones.corte_pendiente(abono) if resuelve else None,
        "puede_reemplazar": solicita and activa and activa.estado == "APROBADA" and not activa.reemplazo_id
        and abono.obligacion.estado == "PENDIENTE" and abono.obligacion.saldo_pendiente > 0,
    }


@login_required
@acceso_financiero_requerido
@require_POST
def solicitar_reversion(request, pk):
    abono = get_object_or_404(limitar_finanzas(Abono.objects.all(), request.user, "obligacion__concepto__comite_id"), pk=pk)
    form = SolicitudForm(request.POST)
    if form.is_valid():
        try:
            reversiones.solicitar(usuario=request.user, abono=abono, **form.cleaned_data)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, "Solicitud registrada para revisión del delegado.")
    else:
        messages.error(request, "Indica el motivo de la reversión en hasta 500 caracteres.")
    return redirect("recibo_abono", abono.folio_recibo)


@login_required
@acceso_financiero_requerido
@require_POST
def resolver_reversion(request, pk):
    qs = ReversionAbono.objects.filter(abono__obligacion__concepto__comite_id__in=reversiones.comites_revision(request.user))
    solicitud = get_object_or_404(qs, pk=pk)
    form = ResolucionForm(request.POST)
    if form.is_valid():
        try:
            resultado = reversiones.resolver(usuario=request.user, solicitud=solicitud, **form.cleaned_data)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, f"Solicitud {resultado.get_estado_display().lower()}.")
    else:
        messages.error(request, "Selecciona una decisión e indica el motivo en hasta 500 caracteres.")
    return redirect("recibo_abono", solicitud.abono.folio_recibo)


@login_required
@require_GET
def reversiones_pendientes(request):
    comites = reversiones.comites_revision(request.user)
    if not comites:
        raise Http404
    pendientes = ReversionAbono.objects.filter(
        estado="PENDIENTE", abono__obligacion__concepto__comite_id__in=comites,
    ).exclude(solicitante=request.user).select_related("abono__obligacion__concepto", "solicitante")
    return render(request, "dashboard/balance/reversiones.html", {
        "page": Paginator(pendientes, 25).get_page(request.GET.get("page")),
    })
