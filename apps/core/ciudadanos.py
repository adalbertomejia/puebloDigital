import unicodedata
from difflib import SequenceMatcher
from .models import Ciudadano


def normalizar_nombre(value):
    return " ".join(
        "".join(
            c
            for c in unicodedata.normalize("NFKD", value.casefold())
            if not unicodedata.combining(c)
        ).split()
    )


def posibles_duplicados(data, exclude_pk=None):
    nombre = normalizar_nombre(
        " ".join(
            data.get(k, "") for k in ("nombre", "apellido_paterno", "apellido_materno")
        )
    )
    matches = []
    for ciudadano in Ciudadano.objects.exclude(pk=exclude_pk).iterator():
        candidate = normalizar_nombre(ciudadano.nombre_completo)
        if (
            candidate == nombre
            or SequenceMatcher(None, candidate, nombre).ratio() >= 0.88
        ):
            matches.append(ciudadano)
    return matches


def relaciones_ciudadano(ciudadano):
    """Include SET_NULL relations too; deletion must never silently orphan access/history."""
    return [
        (
            rel.related_model._meta.verbose_name_plural,
            rel.related_model._default_manager.filter(**{rel.field.name: ciudadano}).count(),
        )
        for rel in ciudadano._meta.related_objects
        if rel.one_to_many or rel.one_to_one
    ]


def puede_eliminar_ciudadano(usuario):
    from .autorizacion import permiso_global_de_modelo
    return (usuario.is_superuser or usuario.is_staff) and (
        permiso_global_de_modelo(usuario, "core.view_ciudadano")
        and permiso_global_de_modelo(usuario, "core.delete_ciudadano")
    )


ORIGENES_EXPEDIENTE = {
    "dashboard_operativo": "Inicio",
    "padron_ciudadanos": "Ciudadanos",
    "control_asistencias": "Control de Asistencias",
    "control_asistencias_faena_detalle": "Detalle de faena",
    "control_asistencias_junta_detalle": "Detalle de junta",
    "control_agua": "Agua",
    "tesoreria_operativa": "Tesorería",
    "tesoreria_concepto_detalle": "Detalle del concepto",
    "resumen_aportaciones": "Resumen de aportaciones",
}


def retorno_ciudadano(request):
    from urllib.parse import urlsplit
    from django.urls import Resolver404, resolve, reverse
    from django.utils.http import url_has_allowed_host_and_scheme

    value = request.POST.get("return_to", request.GET.get("return_to", ""))
    if value.startswith("/") and url_has_allowed_host_and_scheme(value, allowed_hosts=set()):
        try:
            origen = resolve(urlsplit(value).path).url_name
        except (ValueError, Resolver404):
            pass
        else:
            if origen in ORIGENES_EXPEDIENTE:
                return value
    return reverse("padron_ciudadanos")


def url_expediente(pk, return_to):
    from urllib.parse import urlencode
    from django.urls import reverse

    base = reverse("perfil_ciudadano", args=[pk])
    return (
        base
        if return_to == reverse("padron_ciudadanos")
        else base + "?" + urlencode({"return_to": return_to})
    )


def token_operacion(request, key):
    import secrets

    token = secrets.token_urlsafe(24)
    tokens = request.session.get("operaciones_padron", {})
    tokens[token] = key
    request.session["operaciones_padron"] = dict(list(tokens.items())[-30:])
    return token


def consumir_token(request, key):
    from django.contrib import messages

    tokens = request.session.get("operaciones_padron", {})
    token = request.POST.get("operation_token", "")
    if tokens.get(token) != key:
        messages.warning(
            request,
            "La operación ya fue enviada o el formulario caducó. Revisa el expediente antes de repetirla.",
        )
        return False
    del tokens[token]
    request.session["operaciones_padron"] = tokens
    return True
