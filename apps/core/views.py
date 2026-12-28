import csv
import re
import calendar
from datetime import date
from decimal import Decimal
from itertools import chain
from urllib.parse import urlencode, urlsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse, JsonResponse
from django import forms
from django.db import transaction, IntegrityError
from django.db.models.deletion import ProtectedError
from django.db.models import Count, DecimalField, Max, Prefetch, Q, Sum, Subquery, Value
from django.db.models.functions import Coalesce, ExtractYear
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.html import format_html
from django.utils.text import slugify
from django.utils.http import url_has_allowed_host_and_scheme
from django.urls import resolve, reverse
from django.views.decorators.http import require_POST, require_http_methods

from apps.agua.models import Toma
from apps.agua.autorizacion import acceso_agua_requerido, comite_agua, puede_operar_agua
from apps.agua.forms import CuotaMensualAguaForm
from apps.operacion.models import AsistenciaJunta, Faena, Junta, RegistroFaena
from apps.operacion.services import (
    aplicar_filtros_eventos,
    generar_participantes_faena,
    generar_participantes_junta,
)
from apps.tesoreria.models import Cooperacion, Pago
from apps.tesoreria.services import generar_obligaciones_faltantes
from apps.tesoreria.auditoria import registrar_movimiento
from apps.tesoreria.models import RegistroFinanciero
from apps.tesoreria.queries import (
    abonos_filtrados,
    aplicar_filtros_obligaciones,
    anotar_conceptos,
    anotar_obligaciones,
    conceptos_filtrados,
    buscar_movimientos_aportaciones,
)
from apps.tesoreria.forms import BuscarAportacionesForm
from apps.tesoreria.autorizacion import (
    acceso_financiero_requerido, comites_financieros, limitar_finanzas, tiene_acceso_financiero, puede_operar_finanzas, es_delegado_operativo, limitar_cobros,
)


from .forms import CiudadanoOperativoForm, DashboardFormMixin, FaenaOperativaForm, JuntaOperativaForm
from .models import Ciudadano, Manzana, CambioEstadoCiudadano, CambioManzanaCiudadano
from .ciudadanos import (consumir_token, token_operacion, retorno_ciudadano, url_expediente, relaciones_ciudadano, puede_eliminar_ciudadano)
from .forms import EstadoCiudadanoForm, HistorialCiudadanoForm
from .autorizacion import responsabilidades_activas, permiso_global_de_modelo
from apps.operacion.autorizacion import (
    manzanas_responsables as _manzanas_responsables,
    comites_presididos as _comites_presididos,
    comites_operables, comites_consultables, permiso_global_operativo,
    puede_operar_evento as _puede_operar_evento,
    puede_crear_evento as _puede_crear_evento,
    puede_capturar_evento as _puede_capturar_evento,
)
from .query_helpers import filtro_busqueda_ciudadano


class EstadoEventoForm(DashboardFormMixin, forms.Form):
    estado = forms.ChoiceField(label="Nuevo estado")

    def __init__(self, *args, choices=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["estado"].choices = choices
        self._apply_dashboard_widgets()


def _ciudadanos_operativos_queryset(usuario=None):
    filtro_pago = Q() if usuario is None else Q(pagos__comite_id__in=comites_financieros(usuario).values("pk"))
    return Ciudadano.objects.select_related("toma", "manzana").annotate(
        ultimo_pago_fecha=Max("pagos__fecha", filter=filtro_pago),
        adeudos_faena=Count("registros_faena", filter=Q(registros_faena__genera_adeudo=True) & ~Q(registros_faena__faena__estado="CANCELADA") & (Q() if usuario is None or permiso_global_de_modelo(usuario, "core.view_ciudadano") else Q(registros_faena__pk__in=RegistroFaena.objects.visibles_para(usuario).values("pk"))), distinct=True),
    )


def _puede_consultar_padron(usuario):
    return bool(
        usuario.is_authenticated
        and usuario.is_active
        and (
            usuario.is_superuser
            or permiso_global_de_modelo(usuario, "core.view_ciudadano")
            or any(r.tipo == "MANZANA" for r in responsabilidades_activas(usuario))
        )
    )


def _puede_modificar_padron(usuario, accion):
    return bool(
        usuario.is_authenticated
        and usuario.is_active
        and permiso_global_de_modelo(usuario, f"core.{accion}_ciudadano")
    )


from .query_helpers import _anios_antes, filtro_edad_efectiva as _filtro_edad_efectiva


def _filtrar_ciudadanos_operativos(queryset, params):
    from .filtros import filtrar_padron
    return filtrar_padron(queryset, params)


@login_required
def padron_ciudadanos(request):
    if not _puede_consultar_padron(request.user):
        raise Http404
    base_ciudadanos = _ciudadanos_operativos_queryset(request.user).visibles_para(request.user)
    ciudadanos_qs = _filtrar_ciudadanos_operativos(base_ciudadanos, request.GET)
    from django_tables2 import RequestConfig
    from .tablas import CiudadanoTable
    orden = CiudadanoTable(ciudadanos_qs)
    RequestConfig(request, paginate=False).configure(orden)
    paginator = Paginator(orden.data.data, 20)
    ciudadanos_page = paginator.get_page(request.GET.get("page"))
    pagination_params = request.GET.copy()
    pagination_params.pop("page", None)

    context = {
        "ciudadanos": ciudadanos_page,
        "filtros": {
            "q": request.GET.get("q", "").strip(),
            "estado": request.GET.get("estado", "todos"),
            "toma": request.GET.get("toma", "todos"),
            "adeudo": request.GET.get("adeudo", "todos"),
            "manzana": request.GET.get("manzana", "todas"),
            "motivo_alta": request.GET.get("motivo_alta", "todos"),
            "sexo": request.GET.get("sexo", "todos"),
            "rango_edad": request.GET.get("rango_edad", "todas"),
            "fecha_nacimiento": request.GET.get("fecha_nacimiento", "todas"),
            "orden": request.GET.get("orden", "nombre"),
        },
        "manzanas": Manzana.objects.filter(
            pk__in=base_ciudadanos.values("manzana_id")
        ).filter(Q(activa=True) | Q(ciudadanos__isnull=False)).distinct(),
        "motivos_alta": Ciudadano.MotivosAlta.choices,
        "sexos": Ciudadano.Sexos.choices,
        "motivo_alta_permite_vacio": Ciudadano._meta.get_field("motivo_alta").blank,
        "pagination_querystring": pagination_params.urlencode(),
        "metricas": {
            "total": base_ciudadanos.count(),
            "activos": base_ciudadanos.filter(activo=True).count(),
            "inactivos": base_ciudadanos.filter(activo=False).count(),
            "sin_toma": base_ciudadanos.filter(toma__isnull=True).count(),
            "sin_manzana": base_ciudadanos.filter(manzana__isnull=True).count(),
            "activos_sin_manzana": base_ciudadanos.filter(activo=True, manzana__isnull=True).count(),
            "con_adeudo": base_ciudadanos.filter(adeudos_faena__gt=0).count(),
        },
        "crear_ciudadano_url": reverse("crear_ciudadano_operativo"),
        "exportar_ciudadanos_url": reverse("exportar_ciudadanos_csv"),
        "exportar_ciudadanos_querystring": urlencode(
            {key: value for key, value in request.GET.items() if key != "page" and value}
        ),
    }
    from .tablas import CiudadanoTable
    context["tabla_ciudadanos"] = CiudadanoTable(list(ciudadanos_page.object_list), order_by=orden.order_by, retorno=request.get_full_path(), puede_editar=_puede_modificar_padron(request.user, "change"))
    context["puede_crear_ciudadano"] = _puede_modificar_padron(request.user, "add")
    context["mas_filtros"] = any(request.GET.get(k) not in (None, "", "todos", "todas", "nombre") for k in ("motivo_alta", "sexo", "rango_edad", "fecha_nacimiento", "toma", "adeudo", "orden", "contrato", "datos"))
    context["filtros"].update({k: request.GET.get(k, "todos") for k in ("contrato", "datos")})
    if request.headers.get("HX-Request") == "true":
        return render(request, "dashboard/partials/padron_ciudadanos_resultados.html", context)
    return render(request, "dashboard/padron_ciudadanos.html", context)


@login_required
def exportar_ciudadanos_csv(request):
    if not _puede_consultar_padron(request.user):
        raise Http404
    base_ciudadanos = _ciudadanos_operativos_queryset(request.user).visibles_para(request.user)
    ciudadanos = _filtrar_ciudadanos_operativos(base_ciudadanos, request.GET)
    manzana = request.GET.get("manzana", "todas")
    if manzana == "sin_asignar":
        filename_context = "_sin_manzana"
    elif manzana.isdigit():
        filename_context = f"_manzana_{manzana}"
    else:
        filename_context = ""
    filename = f"ciudadanos{filename_context}_{timezone.localdate().isoformat()}.csv"
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow([
        "ID",
        "Nombre",
        "Apellido paterno",
        "Apellido materno",
        "Nombre completo",
        "No. de contrato",
        "Manzana",
        "Fecha de nacimiento",
        "Edad registrada",
        "Edad actual",
        "Sexo",
        "Motivo de alta",
        "Labor social",
        "Estado",
        "Fecha de registro",
    ])

    for ciudadano in ciudadanos:
        writer.writerow([
            ciudadano.pk,
            ciudadano.nombre,
            ciudadano.apellido_paterno,
            ciudadano.apellido_materno,
            ciudadano.nombre_completo,
            ciudadano.numero_contrato or "",
            ciudadano.manzana.nombre if ciudadano.manzana else "Sin asignar",
            ciudadano.fecha_nacimiento.isoformat() if ciudadano.fecha_nacimiento else "",
            ciudadano.edad if ciudadano.edad is not None else "",
            ciudadano.edad_actual if ciudadano.edad_actual is not None else "Sin información",
            ciudadano.get_sexo_display(),
            ciudadano.get_motivo_alta_display() or "Sin motivo registrado",
            ciudadano.labor_social,
            "Activo" if ciudadano.activo else "Inactivo",
            timezone.localtime(ciudadano.created_at).strftime("%Y-%m-%d %H:%M"),
        ])

    return response


def _puede_guardar_ciudadano(usuario, accion):
    return _puede_modificar_padron(usuario, accion) and permiso_global_de_modelo(
        usuario, "core.view_ciudadano",
    )


def _guardar_ciudadano(request, pk=None):
    accion = "change" if pk else "add"
    if not _puede_guardar_ciudadano(request.user, accion):
        raise Http404
    ciudadano = get_object_or_404(Ciudadano.objects.visibles_para(request.user), pk=pk) if pk else None
    form = CiudadanoOperativoForm(request.POST if request.method == "POST" else None, instance=ciudadano)
    return_to = retorno_ciudadano(request)
    key = f"guardar:{pk}"
    if request.method == "POST" and form.is_valid():
        if consumir_token(request, key):
            with transaction.atomic():
                anterior = Ciudadano.objects.select_for_update().get(pk=pk).manzana_id if pk else None
                ciudadano = form.save()
                if pk and anterior != ciudadano.manzana_id:
                    CambioManzanaCiudadano.objects.create(
                        ciudadano=ciudadano, anterior_id=anterior,
                        nueva_id=ciudadano.manzana_id, usuario=request.user,
                    )
            messages.success(request, f"Se guardó correctamente a {ciudadano.nombre_completo}.")
            return redirect(url_expediente(ciudadano.pk, return_to))
        return redirect(url_expediente(pk, return_to) if pk else return_to)
    return render(request, "dashboard/ciudadano_form.html", {
        "form": form, "title": "Editar ciudadano" if pk else "Agregar ciudadano",
        "description": "Datos del padrón y manzana actual. El cambio territorial conserva los eventos y obligaciones históricos.",
        "submit_label": "Guardar cambios" if pk else "Guardar ciudadano",
        "cancel_url": url_expediente(pk, return_to) if pk else return_to,
        "return_to": return_to, "operation_token": token_operacion(request, key),
        "duplicados": getattr(form, "duplicados", []),
    })


@login_required
@require_http_methods(["GET", "POST"])
def crear_ciudadano_operativo(request):
    return _guardar_ciudadano(request)


@login_required
@require_http_methods(["GET", "POST"])
def editar_ciudadano_operativo(request, pk):
    return _guardar_ciudadano(request, pk)


@login_required
@require_http_methods(["GET", "POST"])
def estado_ciudadano(request, pk):
    if not _puede_modificar_padron(request.user, "change") or not permiso_global_de_modelo(request.user, "core.view_ciudadano"):
        raise Http404
    ciudadano = get_object_or_404(Ciudadano.objects.visibles_para(request.user), pk=pk)
    key = f"estado:{pk}:{ciudadano.activo}"
    form = EstadoCiudadanoForm(request.POST if request.method == "POST" else None, initial={"fecha": timezone.localdate()})
    return_to = retorno_ciudadano(request)
    if request.method == "POST" and form.is_valid():
        if consumir_token(request, key):
            with transaction.atomic():
                ciudadano = Ciudadano.objects.select_for_update().get(pk=pk)
                if request.POST.get("activo_anterior") != str(ciudadano.activo):
                    messages.warning(request, "El estado cambió. Revisa el expediente antes de operar.")
                else:
                    ciudadano.activo = not ciudadano.activo
                    ciudadano.fecha_baja = None if ciudadano.activo else form.cleaned_data["fecha"]
                    ciudadano.motivo_baja = "" if ciudadano.activo else form.cleaned_data["motivo"]
                    ciudadano.save(update_fields=["activo", "fecha_baja", "motivo_baja", "updated_at"])
                    CambioEstadoCiudadano.objects.create(ciudadano=ciudadano, usuario=request.user, activo=ciudadano.activo, **form.cleaned_data)
                    messages.success(request, "Ciudadano reactivado." if ciudadano.activo else "Baja registrada. Se conservan todos los antecedentes.")
        return redirect(url_expediente(pk, return_to))
    return render(request, "dashboard/ciudadano_form.html", {
        "form": form, "title": "Dar de baja" if ciudadano.activo else "Reactivar ciudadano",
        "description": ciudadano.nombre_completo, "submit_label": "Confirmar cambio de estado",
        "cancel_url": url_expediente(pk, return_to), "return_to": return_to,
        "operation_token": token_operacion(request, key), "activo_anterior": str(ciudadano.activo),
    })


@login_required
@require_http_methods(["GET", "POST"])
def eliminar_ciudadano(request, pk):
    if not puede_eliminar_ciudadano(request.user):
        raise Http404
    ciudadano = get_object_or_404(Ciudadano.objects.visibles_para(request.user), pk=pk)
    key = f"eliminar:{pk}"
    return_to = retorno_ciudadano(request)
    def relaciones(obj):
        bloqueos = [(label, n) for label, n in relaciones_ciudadano(obj) if n]
        for rel in obj._meta.related_objects:
            if rel.one_to_one and hasattr(obj, rel.get_accessor_name()):
                bloqueos.append((rel.related_model._meta.verbose_name, 1))
        return bloqueos
    bloqueos = relaciones(ciudadano)
    if request.method == "POST" and consumir_token(request, key):
        try:
            with transaction.atomic():
                ciudadano = Ciudadano.objects.select_for_update().get(pk=pk)
                if relaciones(ciudadano):
                    raise ProtectedError("Existen antecedentes o relaciones.", {ciudadano})
                ciudadano.delete()
            messages.success(request, "Se eliminó el registro sin antecedentes.")
            return redirect(return_to)
        except ProtectedError:
            messages.error(request, "No se puede eliminar: existen antecedentes o relaciones. Usa la baja. Los duplicados con historial requieren revisión manual, sin fusión automática.")
            return redirect(url_expediente(pk, return_to))
    return render(request, "dashboard/eliminar_ciudadano.html", {
        "ciudadano": ciudadano, "relaciones": bloqueos, "return_to": return_to,
        "operation_token": token_operacion(request, key),
    })


def _filtrar_tomas_operativas(queryset, params):
    from apps.agua.filtros import TomasFilter
    filtro = TomasFilter(params, queryset=queryset)
    return (filtro.qs if filtro.is_valid() else queryset.none()).order_by("estado", "numero_toma")


@login_required
@acceso_agua_requerido
def control_agua(request):
    tomas_base = Toma.objects.select_related("ciudadano")
    tomas_qs = _filtrar_tomas_operativas(tomas_base, request.GET)
    paginator = Paginator(tomas_qs, 20)
    tomas_page = paginator.get_page(request.GET.get("page"))
    tomas_page.object_list = list(tomas_page.object_list)
    visibles = set(Ciudadano.objects.visibles_para(request.user).filter(pk__in=[t.ciudadano_id for t in tomas_page.object_list]).values_list("pk", flat=True))
    for toma in tomas_page.object_list:
        toma.puede_ver_expediente = toma.ciudadano_id in visibles

    total_tomas = Toma.objects.count()
    tomas_activas = Toma.objects.filter(estado=Toma.Estados.ACTIVA).count()
    tomas_suspendidas = Toma.objects.filter(estado=Toma.Estados.SUSPENDIDA).count()
    tomas_canceladas = Toma.objects.filter(estado=Toma.Estados.CANCELADA).count()
    tomas_sin_ciudadano = Toma.objects.filter(ciudadano__isnull=True).count()
    costo_anual_total = Toma.objects.aggregate(total=Sum("costo_anual"))["total"] or 0

    revision_qs = (
        Toma.objects.select_related("ciudadano")
        .filter(Q(ciudadano__isnull=True) | Q(estado__in=[Toma.Estados.SUSPENDIDA, Toma.Estados.CANCELADA]) | Q(ubicacion=""))
        .order_by("estado", "numero_toma")[:8]
    )

    try:
        comite = comite_agua()
        ultima_cuota = ConceptoTesoreria.objects.filter(comite=comite, origen="AGUA", periodo_agua__isnull=False).order_by("-periodo_agua").first()
    except ValidationError:
        ultima_cuota = None
    sin_contrato = tomas_base.filter(Q(ciudadano__numero_contrato__isnull=True) | Q(ciudadano__numero_contrato="")).count()
    context = {
        "ultima_cuota": ultima_cuota,
        "tomas": tomas_page,
        "filtros": {
            "q": request.GET.get("q", "").strip(),
            "estado": request.GET.get("estado", "todas"),
            "asociacion": request.GET.get("asociacion", "todas"),
        },
        "metricas": {
            "total_tomas": total_tomas,
            "tomas_activas": tomas_activas,
            "tomas_suspendidas": tomas_suspendidas,
            "tomas_canceladas": tomas_canceladas,
            "tomas_sin_ciudadano": tomas_sin_ciudadano, "tomas_sin_contrato": sin_contrato,
            "costo_anual_total": costo_anual_total,
        },
        "distribucion": {
            "activas": round((tomas_activas / total_tomas) * 100) if total_tomas else 0,
            "suspendidas": round((tomas_suspendidas / total_tomas) * 100) if total_tomas else 0,
            "sin_ciudadano": round((tomas_sin_ciudadano / total_tomas) * 100) if total_tomas else 0,
            "sin_contrato": round((sin_contrato / total_tomas) * 100) if total_tomas else 0,
            "canceladas": round((tomas_canceladas / total_tomas) * 100) if total_tomas else 0,
        },
        "tomas_revision": revision_qs,
    }
    return render(request, "dashboard/control_agua.html", context)

def home(request):
    return render(request, "home.html")


@login_required
def dashboard_operativo(request):
    q = request.GET.get("q", "").strip()
    ciudadanos_qs = (
        Ciudadano.objects.visibles_para(request.user).select_related("toma", "manzana")
        .annotate(
            total_pagos=Count("pagos", filter=Q(pagos__comite_id__in=comites_financieros(request.user).values("pk")), distinct=True),
            ultimo_pago_fecha=Max("pagos__fecha", filter=Q(pagos__comite_id__in=comites_financieros(request.user).values("pk"))),
            adeudos_faena=Count("registros_faena", filter=Q(registros_faena__genera_adeudo=True), distinct=True),
            ultima_faena_fecha=Max("registros_faena__faena__fecha"),
        )
        .order_by("apellido_paterno", "apellido_materno", "nombre")
    )

    if q:
        ciudadanos_qs = ciudadanos_qs.filter(
            filtro_busqueda_ciudadano(q, extra_fields=("toma__numero_toma",))
        )

    paginator = Paginator(ciudadanos_qs, 12)
    ciudadanos_page = paginator.get_page(request.GET.get("page"))

    context = {
        "q": q,
        "puede_editar_ciudadanos": _puede_guardar_ciudadano(request.user, "change"),
        "ciudadanos": ciudadanos_page,
    }
    if request.headers.get("HX-Request") == "true":
        return render(request, "dashboard/partials/inicio_ciudadanos_resultados.html", context)

    usuario = request.user
    hoy = timezone.localdate()
    pagos = limitar_finanzas(Pago.objects.all(), usuario)
    puede_ver_agua = puede_operar_agua(usuario)
    tarjeta_agua = None
    if puede_ver_agua:
        tarjeta_agua = Toma.objects.aggregate(
            suspendidas=Count("pk", filter=Q(estado=Toma.Estados.SUSPENDIDA)),
            canceladas=Count("pk", filter=Q(estado=Toma.Estados.CANCELADA)),
            sin_ciudadano=Count("pk", filter=Q(ciudadano__isnull=True)),
        )

    actividad = []
    for tipo, registros in (
        ("Pago", pagos),
        ("Cooperación", limitar_finanzas(Cooperacion.objects.all(), usuario)),
    ):
        for registro in registros.select_related("ciudadano", "comite").order_by("-created_at", "-pk")[:5]:
            actividad.append({
                "tipo": tipo, "fecha": registro.created_at, "titulo": registro.ciudadano.nombre_completo,
                "detalle": f"{registro.comite} · {registro.get_tipo_display()}",
                "monto": registro.monto,
            })

    abonos = limitar_finanzas(Abono.objects.all(), usuario, "obligacion__concepto__comite_id")
    for abono in abonos.select_related("obligacion__ciudadano", "obligacion__concepto__comite").order_by("-created_at", "-pk")[:5]:
        actividad.append({
            "tipo": "Abono", "fecha": abono.created_at, "titulo": abono.obligacion.ciudadano.nombre_completo,
            "detalle": abono.obligacion.concepto.concepto, "monto": abono.monto,
        })

    for tipo, modelo, campo, ruta in (
        ("Faena", Faena, "descripcion", "control_asistencias_faena_detalle"),
        ("Junta", Junta, "tema", "control_asistencias_junta_detalle"),
    ):
        eventos = modelo.objects.visibles_para(usuario).select_related("comite", "manzana").order_by("-created_at", "-pk")[:5]
        for evento in eventos:
            actividad.append({
                "tipo": tipo, "fecha": evento.created_at, "titulo": getattr(evento, campo),
                "detalle": f"{evento.comite or evento.manzana or 'Comunidad'} · {evento.get_estado_display()}",
                "url": reverse(ruta, args=[evento.pk]),
            })

    context.update({
        "puede_registrar_ciudadano": _puede_guardar_ciudadano(usuario, "add"),
        "puede_registrar_abono": puede_operar_finanzas(usuario) and not es_delegado_operativo(usuario),
        "metricas": {
            "total_ciudadanos": Ciudadano.objects.visibles_para(usuario).count(),
            "ciudadanos_activos": Ciudadano.objects.visibles_para(usuario).filter(activo=True).count(),
            "morosos_faena": RegistroFaena.objects.visibles_para(usuario).filter(genera_adeudo=True).exclude(faena__estado="CANCELADA").values("ciudadano").distinct().count(),
            "pagos_mes": pagos.filter(fecha__month=hoy.month, fecha__year=hoy.year).count(),
        },
        "actividad_reciente": sorted(actividad, key=lambda item: item["fecha"], reverse=True)[:5],
        "tarjeta_agua": tarjeta_agua,
    })
    return render(request, "dashboard/operativo.html", context)


@login_required
def mis_responsabilidades(request):
    from apps.comites.models import PerfilAcceso

    perfil = PerfilAcceso.objects.select_related("ciudadano__manzana").filter(user=request.user).first()
    return render(
        request,
        "dashboard/mis_responsabilidades.html",
        {
            "responsabilidades": responsabilidades_activas(request.user),
            "ciudadano_vinculado": perfil.ciudadano if perfil else None,
        },
    )


def _can_delete_operacion_event(user, permission_codename):
    return permiso_global_operativo(user, permission_codename)


def _money(value):
    return f"${value:.2f}"


def _evento_operativo_form_view(
    request,
    form_class,
    event_label,
    description,
    detail_url_name,
    *,
    instance=None,
    manzana_restringida_id=None,
    comites_restringidos_ids=None,
    manzanas_restringidas_ids=None,
    delete_url_name="",
    delete_permission="",
):
    is_edit = instance is not None
    if request.method == "POST":
        form = form_class(request.POST, instance=instance)
    else:
        form = form_class(instance=instance)

    if manzanas_restringidas_ids is not None:
        # A president who also represents a block retains both responsibilities.
        form.fields["manzana"].queryset = Manzana.objects.filter(pk__in=manzanas_restringidas_ids, activa=True)
        form.fields["comite"].queryset = Comite.objects.filter(pk__in=comites_restringidos_ids, activo=True)
    elif manzana_restringida_id:
        form.fields["alcance"].choices = [(form.instance.Alcances.MANZANA, "Por manzana")]
        form.fields["manzana"].queryset = Manzana.objects.filter(pk=manzana_restringida_id, activa=True)
        form.fields["manzana"].initial = manzana_restringida_id
        form.fields.pop("comite", None)
        form.fields["motivo"].required = instance is None or bool(instance.motivo)
        if instance is not None:
            form.fields["manzana"].queryset = Manzana.objects.filter(pk=manzana_restringida_id)
        else:
            form.fields["manzana"].queryset = Manzana.objects.filter(pk=manzana_restringida_id, activa=True)
    elif comites_restringidos_ids is not None:
        form.fields["alcance"].choices = [(form.instance.Alcances.GENERAL, "Toda la comunidad")]
        form.fields["manzana"].initial = None
        form.fields.pop("manzana", None)
        if instance is not None:
            form.fields.pop("comite", None)
        else:
            form.fields["comite"].queryset = Comite.objects.filter(
                pk__in=comites_restringidos_ids, activo=True
            )

    if request.method == "POST":
        if form.is_valid():
            if manzanas_restringidas_ids is not None and not _puede_operar_evento(request.user, form.instance):
                raise Http404
            event = form.save()
            action = "actualizó" if is_edit else "creó"
            messages.success(request, f"Se {action} correctamente la {event_label.lower()}.")
            return redirect(detail_url_name, event.pk)
        messages.error(request, "Revisa los campos marcados antes de guardar.")

    cancel_url = reverse(detail_url_name, args=[instance.pk]) if is_edit else reverse("dashboard_operativo")
    can_delete = bool(is_edit and delete_permission and _can_delete_operacion_event(request.user, delete_permission))
    delete_url = reverse(delete_url_name, args=[instance.pk]) if can_delete and delete_url_name else ""
    return render(
        request,
        "dashboard/evento_form.html",
        {
            "form": form,
            "event_label": event_label,
            "title": f"Editar {event_label.lower()}" if is_edit else f"Crear nueva {event_label.lower()}",
            "description": description,
            "submit_label": f"Guardar cambios" if is_edit else f"Guardar {event_label.lower()}",
            "cancel_url": cancel_url,
            "cancel_label": "Volver al detalle" if is_edit else "Volver al dashboard",
            "can_delete": can_delete,
            "delete_url": delete_url,
        },
    )


def _crear_evento_operativo(request, form_class, event_label, description, detail_url_name):
    model = form_class._meta.model
    if not _puede_crear_evento(request.user, model):
        raise Http404
    manzanas = _manzanas_responsables(request.user)
    if not permiso_global_operativo(request.user, f"operacion.add_{model._meta.model_name}"):
        comites_presididos = comites_operables(request.user)
        if comites_presididos and manzanas:
            return _evento_operativo_form_view(
                request, form_class, event_label, description, detail_url_name,
                comites_restringidos_ids=comites_presididos,
                manzanas_restringidas_ids=manzanas,
            )
        if comites_presididos:
            return _evento_operativo_form_view(
                request, form_class, event_label, description, detail_url_name,
                comites_restringidos_ids=comites_presididos,
            )
        if len(manzanas) != 1:
            raise Http404
        return _evento_operativo_form_view(
            request, form_class, event_label, description, detail_url_name,
            manzana_restringida_id=manzanas[0],
        )
    return _evento_operativo_form_view(request, form_class, event_label, description, detail_url_name)


@login_required
def crear_faena_operativa(request):
    return _crear_evento_operativo(
        request,
        FaenaOperativaForm,
        "Faena",
        "Registra una faena comunitaria y continúa el seguimiento desde Control de Asistencias.",
        "control_asistencias_faena_detalle",
    )


@login_required
def crear_junta_operativa(request):
    return _crear_evento_operativo(
        request,
        JuntaOperativaForm,
        "Junta",
        "Programa una junta comunitaria con la información necesaria para su seguimiento operativo.",
        "control_asistencias_junta_detalle",
    )


@login_required
def editar_faena_operativa(request, faena_id):
    faena = get_object_or_404(Faena.objects.visibles_para(request.user).select_related("comite"), pk=faena_id)
    if not _puede_operar_evento(request.user, faena):
        raise Http404
    es_global = permiso_global_operativo(request.user, "operacion.change_faena")
    comites_presididos = [faena.comite_id] if faena.alcance == Faena.Alcances.GENERAL and not es_global else None
    return _evento_operativo_form_view(
        request,
        FaenaOperativaForm,
        "Faena",
        "Actualiza la información operativa de la faena sin salir del flujo de Control de Asistencias.",
        "control_asistencias_faena_detalle",
        instance=faena,
        manzana_restringida_id=faena.manzana_id if faena.alcance == Faena.Alcances.MANZANA and not es_global else None,
        comites_restringidos_ids=comites_presididos,
        delete_url_name="eliminar_faena_operativa",
        delete_permission="operacion.delete_faena",
    )


@login_required
def editar_junta_operativa(request, junta_id):
    junta = get_object_or_404(Junta.objects.visibles_para(request.user).select_related("comite", "manzana"), pk=junta_id)
    if not _puede_operar_evento(request.user, junta):
        raise Http404
    es_global = permiso_global_operativo(request.user, "operacion.change_junta")
    comites_presididos = [junta.comite_id] if junta.alcance == Junta.Alcances.GENERAL and not es_global else None
    return _evento_operativo_form_view(
        request,
        JuntaOperativaForm,
        "Junta",
        "Actualiza la información operativa de la junta sin salir del flujo de Control de Asistencias.",
        "control_asistencias_junta_detalle",
        instance=junta,
        manzana_restringida_id=junta.manzana_id if junta.alcance == Junta.Alcances.MANZANA and not es_global else None,
        comites_restringidos_ids=comites_presididos,
        delete_url_name="eliminar_junta_operativa",
        delete_permission="operacion.delete_junta",
    )


def _confirmar_eliminacion(request, *, obj, object_type, object_label, cancel_url, success_redirect_name, permission, error_message, success_message, warning_message, deletion_summary):
    if not permiso_global_operativo(request.user, permission):
        messages.error(request, error_message)
        return redirect(cancel_url)
    if request.method == "POST":
        try:
            with transaction.atomic():
                obj.delete()
        except ProtectedError:
            messages.error(request, "No se pudo eliminar porque existen registros protegidos relacionados.")
            return redirect(cancel_url)
        messages.success(request, success_message)
        return redirect(success_redirect_name)
    return render(request, "dashboard/confirmar_eliminacion.html", {"object_type": object_type, "object_label": object_label, "warning_message": warning_message, "deletion_summary": deletion_summary, "cancel_url": cancel_url})


@login_required
def eliminar_faena_operativa(request, faena_id):
    faena = get_object_or_404(Faena.objects.select_related("comite"), pk=faena_id)
    registros = faena.registros.all()
    total_registros = registros.count()
    pendientes = registros.filter(estatus=RegistroFaena.Estatus.PENDIENTE).count()
    registrados = total_registros - pendientes
    registros_con_adeudo = registros.filter(genera_adeudo=True).count()
    monto_adeudos = registros.filter(genera_adeudo=True).aggregate(total=Sum("monto_adeudo"))["total"] or Decimal("0.00")
    return _confirmar_eliminacion(request, obj=faena, object_type="faena", object_label=faena.descripcion, cancel_url=reverse("control_asistencias_faena_detalle", args=[faena.pk]), success_redirect_name="control_asistencias", permission="operacion.delete_faena", error_message="No tienes permisos para eliminar faenas.", success_message="La faena fue eliminada correctamente.", warning_message="Esta acción eliminará permanentemente la faena y todos sus registros de asistencia relacionados. También se eliminará la información de adeudos asociada directamente a esos registros. Esta acción no se puede deshacer.", deletion_summary=[{"label": "Descripción", "value": faena.descripcion}, {"label": "Fecha", "value": faena.fecha}, {"label": "Comité", "value": faena.comite.nombre}, {"label": "Total de registros generados", "value": total_registros}, {"label": "Registros pendientes", "value": pendientes}, {"label": "Asistencias registradas", "value": registrados}, {"label": "Registros con adeudo", "value": registros_con_adeudo}, {"label": "Monto total de adeudos", "value": _money(monto_adeudos)}])


@login_required
def eliminar_junta_operativa(request, junta_id):
    junta = get_object_or_404(Junta.objects.select_related("comite", "manzana"), pk=junta_id)
    asistencias = junta.asistencias.all()
    total_asistencias = asistencias.count()
    pendientes = asistencias.filter(estatus=AsistenciaJunta.Estatus.PENDIENTE).count()
    capturadas = total_asistencias - pendientes
    registros_con_adeudo = asistencias.filter(genera_adeudo=True).count()
    monto_adeudos = asistencias.filter(genera_adeudo=True).aggregate(total=Sum("monto_adeudo"))["total"] or Decimal("0.00")
    return _confirmar_eliminacion(request, obj=junta, object_type="junta", object_label=junta.tema, cancel_url=reverse("control_asistencias_junta_detalle", args=[junta.pk]), success_redirect_name="control_asistencias", permission="operacion.delete_junta", error_message="No tienes permisos para eliminar juntas.", success_message="La junta fue eliminada correctamente.", warning_message="Esta acción eliminará permanentemente la junta y todos sus registros de asistencia relacionados. También se eliminará la información de adeudos asociada directamente a esos registros. Esta acción no se puede deshacer.", deletion_summary=[{"label": "Tema", "value": junta.tema}, {"label": "Fecha", "value": junta.fecha}, {"label": "Comité", "value": junta.comite.nombre}, {"label": "Total de asistencias generadas", "value": total_asistencias}, {"label": "Registros pendientes", "value": pendientes}, {"label": "Asistencias capturadas", "value": capturadas}, {"label": "Registros con adeudo", "value": registros_con_adeudo}, {"label": "Monto total de adeudos", "value": _money(monto_adeudos)}])


@login_required
def generar_registros_faena(request, faena_id):
    if request.method != "POST":
        return redirect("dashboard_operativo")

    faena = get_object_or_404(Faena.objects.visibles_para(request.user).select_related("manzana"), pk=faena_id)
    if not _puede_operar_evento(request.user, faena):
        raise Http404
    if faena.estado != Faena.Estados.PROGRAMADA:
        messages.error(request, "Solo se pueden generar registros para faenas programadas.")
        return redirect("dashboard_operativo")
    creados, existentes, objetivo = generar_participantes_faena(faena)
    if not objetivo:
        messages.info(request, "No existen ciudadanos activos para el alcance seleccionado.")
    elif existentes:
        messages.success(request, f"Se crearon {creados} participantes. {existentes} registros ya existían.")
    elif faena.alcance == Faena.Alcances.MANZANA:
        messages.success(request, f"Se crearon {creados} participantes de {faena.manzana}.")
    else:
        messages.success(request, f"Se crearon {creados} participantes para una faena de toda la comunidad.")
    return redirect(_retorno_asistencias(request, reverse("dashboard_operativo")))


@login_required
def generar_registros_junta(request, junta_id):
    if request.method != "POST":
        return redirect("dashboard_operativo")

    junta = get_object_or_404(Junta.objects.visibles_para(request.user).select_related("manzana"), pk=junta_id)
    if not _puede_operar_evento(request.user, junta):
        raise Http404
    if junta.estado != Junta.Estados.PROGRAMADA:
        messages.error(request, "Solo se pueden generar registros para juntas programadas.")
        return redirect("dashboard_operativo")
    creados, existentes, objetivo = generar_participantes_junta(junta)
    if not objetivo:
        messages.info(request, "No existen ciudadanos activos para el alcance seleccionado.")
    elif existentes:
        messages.success(request, f"Se crearon {creados} participantes. {existentes} registros ya existían.")
    elif junta.alcance == Junta.Alcances.MANZANA:
        messages.success(request, f"Se crearon {creados} participantes de {junta.manzana}.")
    else:
        messages.success(request, f"Se crearon {creados} participantes para una junta de toda la comunidad.")
    return redirect(_retorno_asistencias(request, reverse("dashboard_operativo")))


def _attendance_queryset(model, relation_name, pending_status, usuario=None):
    """Annotate event querysets with operational attendance metrics."""
    queryset = model.objects.visibles_para(usuario) if usuario is not None else model.objects.all()
    participant_model = model._meta.get_field(relation_name).related_model
    if usuario is not None and not usuario.is_superuser and not permiso_global_operativo(usuario, f"operacion.view_{participant_model._meta.model_name}"):
        manzana_ids = _manzanas_responsables(usuario)
        comite_ids = comites_consultables(usuario)
        event_relation = "faena" if model is Faena else "junta"
        scoped_filter = Q(pk__in=[])
        if manzana_ids:
            scoped_filter |= Q(**{f"{relation_name}__ciudadano__manzana_id__in": manzana_ids})
        if comite_ids:
            scoped_filter |= Q(**{
                f"{relation_name}__{event_relation}__alcance": "GENERAL",
                f"{relation_name}__{event_relation}__comite_id__in": comite_ids,
            })
    else:
        scoped_filter = Q()
    return queryset.select_related("comite", "manzana").annotate(
        total_participantes=Count(relation_name, filter=scoped_filter, distinct=True),
        asistencias_registradas=Count(
            relation_name,
            filter=scoped_filter & ~Q(**{f"{relation_name}__estatus": pending_status}),
            distinct=True,
        ),
        pendientes=Count(
            relation_name,
            filter=scoped_filter & Q(**{f"{relation_name}__estatus": pending_status}),
            distinct=True,
        ),
        cantidad_adeudos=Count(
            relation_name,
            filter=scoped_filter & Q(**{f"{relation_name}__genera_adeudo": True}),
            distinct=True,
        ),
        monto_total_adeudos=Sum(
            f"{relation_name}__monto_adeudo",
            filter=scoped_filter & Q(**{f"{relation_name}__genera_adeudo": True}),
        ),
    )


def _estado_captura(total, pendientes):
    if not total:
        return "Sin participantes registrados"
    if pendientes:
        return "Captura pendiente"
    return "Captura completa"


def _retorno_asistencias(request, default=None):
    listado = reverse("control_asistencias")
    retorno = request.GET.get("return_to", "")
    if retorno.split("#", 1)[0].split("?", 1)[0] == listado and url_has_allowed_host_and_scheme(retorno, allowed_hosts=set()):
        return retorno
    return default or listado


def _url_asistencia(url, retorno):
    return f"{url}?{urlencode({'return_to': retorno})}"


def _decorate_attendance_events(events, description_attr, admin_url_name, capture_url_name, detail_url_name, generate_url_name):
    for event in events:
        total = event.total_participantes or 0
        registradas = event.asistencias_registradas or 0
        pendientes = event.pendientes or 0
        event.descripcion_operativa = getattr(event, description_attr)
        event.estado_captura = _estado_captura(total, pendientes)
        event.porcentaje_asistencia = round((registradas / total) * 100) if total else 0
        event.cantidad_adeudos = event.cantidad_adeudos or 0
        event.monto_total_adeudos = event.monto_total_adeudos or 0
        event.can_capture = event.estado == event.Estados.PROGRAMADA and total > 0 and pendientes > 0
        event.estado_edit_url = reverse("editar_estado_evento", args=[event.__class__.__name__.lower(), event.pk])
        event.admin_change_url = reverse(admin_url_name, args=[event.pk])
        event.capture_url = reverse(capture_url_name, args=[event.pk])
        event.sequential_capture_url = reverse(f"captura_asistencia_secuencial_{event.__class__.__name__.lower()}", args=[event.pk])
        event.generate_url = reverse(generate_url_name, args=[event.pk])
        event.detail_url = reverse(detail_url_name, args=[event.pk])

    return events


MESES = [
    (1, "Enero"),
    (2, "Febrero"),
    (3, "Marzo"),
    (4, "Abril"),
    (5, "Mayo"),
    (6, "Junio"),
    (7, "Julio"),
    (8, "Agosto"),
    (9, "Septiembre"),
    (10, "Octubre"),
    (11, "Noviembre"),
    (12, "Diciembre"),
]


def _attendance_years(usuario=None):
    faenas = Faena.objects.visibles_para(usuario) if usuario is not None else Faena.objects.all()
    juntas = Junta.objects.visibles_para(usuario) if usuario is not None else Junta.objects.all()
    faena_years = faenas.annotate(year=ExtractYear("fecha")).values_list("year", flat=True)
    junta_years = juntas.annotate(year=ExtractYear("fecha")).values_list("year", flat=True)
    return sorted({year for year in chain(faena_years, junta_years) if year}, reverse=True)


def _filtrar_eventos_asistencia(queryset, params, description_field, tipo_actividad):
    return aplicar_filtros_eventos(
        queryset, params=params, description_field=description_field, tipo_actividad=tipo_actividad
    )


def _page_querystring(request, page_param, page_number):
    params = request.GET.copy()
    params[page_param] = page_number
    return urlencode(params, doseq=True)


def _paginate_events(request, queryset, page_param):
    page = Paginator(queryset, 12).get_page(request.GET.get(page_param))
    page.previous_querystring = (
        _page_querystring(request, page_param, page.previous_page_number()) if page.has_previous() else ""
    )
    page.next_querystring = (
        _page_querystring(request, page_param, page.next_page_number()) if page.has_next() else ""
    )
    return page


@login_required
def control_asistencias(request):
    faenas_qs = _filtrar_eventos_asistencia(
        _attendance_queryset(Faena, "registros", RegistroFaena.Estatus.PENDIENTE, request.user),
        request.GET,
        "descripcion",
        "faena",
    )
    alcance = request.GET.get("alcance", "todos")
    manzana = request.GET.get("manzana", "todas")
    juntas_qs = _filtrar_eventos_asistencia(
        _attendance_queryset(Junta, "asistencias", AsistenciaJunta.Estatus.PENDIENTE, request.user),
        request.GET,
        "tema",
        "junta",
    )
    faenas_page = _paginate_events(request, faenas_qs, "faenas_page")
    juntas_page = _paginate_events(request, juntas_qs, "juntas_page")
    faenas = _decorate_attendance_events(
        faenas_page.object_list,
        "descripcion",
        "editar_faena_operativa",
        "captura_asistencia_faena",
        "control_asistencias_faena_detalle",
        "generar_registros_faena",
    )
    juntas = _decorate_attendance_events(
        juntas_page.object_list,
        "tema",
        "editar_junta_operativa",
        "captura_asistencia_junta",
        "control_asistencias_junta_detalle",
        "generar_registros_junta",
    )
    for evento in chain(faenas, juntas):
        retorno = f"{request.get_full_path()}#{evento._meta.model_name}-{evento.pk}"
        for atributo in ("detail_url", "capture_url", "sequential_capture_url", "generate_url"):
            setattr(evento, atributo, _url_asistencia(getattr(evento, atributo), retorno))
        puede_operar = _puede_operar_evento(request.user, evento)
        evento.puede_operar = puede_operar
        evento.can_generate = puede_operar and evento.estado == evento.Estados.PROGRAMADA
        puede_capturar = _puede_capturar_evento(request.user, evento)
        evento.can_capture = evento.can_capture and puede_capturar
        if not puede_capturar or evento.estado != evento.Estados.PROGRAMADA:
            evento.sequential_capture_url = ""
        if not puede_operar:
            evento.admin_change_url = ""
            evento.estado_edit_url = ""

    return render(
        request,
        "dashboard/control_asistencias.html",
        {
            "resultados": faenas_page.paginator.count + juntas_page.paginator.count,
            "puede_crear_faena": _puede_crear_evento(request.user, Faena),
            "puede_crear_junta": _puede_crear_evento(request.user, Junta),
            "faenas": faenas,
            "juntas": juntas,
            "faenas_page": faenas_page,
            "juntas_page": juntas_page,
            "filtros": {
                "q": request.GET.get("q", "").strip(),
                "mes": request.GET.get("mes", "todos"),
                "anio": request.GET.get("anio", "todos"),
                "alcance": alcance,
                "manzana": manzana,
            },
            "meses": MESES,
            "anios": _attendance_years(request.user),
            "alcances": Faena.Alcances.choices,
            "manzanas": Manzana.objects.filter(
                pk__in=[r.manzana.pk for r in responsabilidades_activas(request.user) if r.tipo == "MANZANA" and r.manzana]
            ).order_by("nombre") if not request.user.is_superuser and not permiso_global_operativo(request.user, "operacion.view_faena") else Manzana.objects.order_by("nombre"),
            "tipo_activo": request.GET.get("tipo", ""),
        },
    )


def _filtrar_participantes(registros, params):
    q = params.get("q", "").strip()
    if q:
        registros = registros.filter(filtro_busqueda_ciudadano(q, prefijo="ciudadano__", extra_fields=("ciudadano__toma__numero_toma",)))
    if params.get("estado") in dict(RegistroFaena.Estatus.choices):
        registros = registros.filter(estatus=params["estado"])
    return registros


def _event_detail_context(event, registros, event_type, description, request=None):
    total = registros.count()
    cantidad_adeudos = registros.filter(genera_adeudo=True).count()
    monto_total_adeudos = registros.filter(genera_adeudo=True).aggregate(total=Sum("monto_adeudo"))["total"] or 0
    registradas = registros.exclude(estatus="PENDIENTE").count()
    pendientes = registros.filter(estatus="PENDIENTE").count()
    porcentaje = round((registradas / total) * 100) if total else 0
    params = request.GET if request is not None else {}
    participantes = _filtrar_participantes(registros, params).select_related("ciudadano").order_by("estatus", "ciudadano__apellido_paterno", "ciudadano__apellido_materno", "ciudadano__nombre", "pk")
    pagina = Paginator(participantes, 25).get_page(params.get("page"))
    consulta = request.GET.copy() if request is not None else {}
    consulta.pop("return_to", None)
    detalle_params = consulta.copy()
    retorno = _retorno_asistencias(request) if request is not None else ""
    if request is not None and retorno != reverse("control_asistencias"):
        detalle_params["return_to"] = retorno
    detalle_querystring = urlencode(detalle_params, doseq=True)
    consulta.pop("page", None)
    return {
        "event": event,
        "event_type": event_type,
        "description": description,
        "metricas": {
            "total_participantes": total,
            "asistencias_registradas": registradas,
            "pendientes": pendientes,
            "porcentaje_asistencia": porcentaje,
            "cantidad_adeudos": cantidad_adeudos,
            "monto_total_adeudos": monto_total_adeudos,
        },
        "estado_captura": _estado_captura(total, pendientes),
        "can_capture": event.estado == event.Estados.PROGRAMADA and total > 0 and pendientes > 0,
        "participantes": pagina, "participantes_page": pagina, "hay_participantes": total > 0,
        "filtro_participante": params.get("q", ""), "filtro_estado": params.get("estado", ""),
        "estados_participante": RegistroFaena.Estatus.choices,
        "consulta_participantes": consulta.urlencode() if request is not None else "",
        "detalle_actual": request.path + (f"?{detalle_querystring}" if detalle_querystring else "") if request is not None else "",
        "list_url": retorno,
        "return_to": detalle_params.get("return_to", ""),
    }


def _csv_filename(event_type, event):
    return f"{event_type.lower()}_{event.pk}_participantes_{event.fecha.isoformat()}.csv"


def _exportar_participantes_csv(event, registros, event_type, description):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    filename = _csv_filename(event_type, event)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.write("\ufeff")

    writer = csv.writer(response)
    encabezados = [
        "Numero",
        "Nombre completo",
        "Estado",
        "Fecha",
        "Tipo de evento",
        "Descripcion",
    ]
    encabezados += ["Alcance", "Manzana"]
    encabezados += [
        "Genera adeudo",
        "Monto adeudo",
        "Observaciones",
    ]
    writer.writerow(encabezados)

    registros = registros.select_related("ciudadano").order_by(
        "ciudadano__apellido_paterno",
        "ciudadano__apellido_materno",
        "ciudadano__nombre",
        "pk",
    )
    for numero, registro in enumerate(registros, start=1):
        fila = [
            numero,
            registro.ciudadano.nombre_completo,
            registro.estatus,
            event.fecha.isoformat(),
            event_type,
            description,
        ]
        fila += [event.get_alcance_display(), str(event.manzana) if event.manzana_id else ""]
        fila += [
            "Sí" if registro.genera_adeudo else "No",
            registro.monto_adeudo,
            registro.observaciones,
        ]
        writer.writerow(fila)

    return response


@login_required
def control_asistencias_faena_detalle(request, faena_id):
    faena = get_object_or_404(Faena.objects.visibles_para(request.user).select_related("comite", "manzana"), pk=faena_id)
    context = _event_detail_context(faena, faena.registros.all().visibles_para(request.user), "Faena", faena.descripcion, request)
    context["admin_change_url"] = reverse("editar_faena_operativa", args=[faena.pk]) if _puede_operar_evento(request.user, faena) else ""
    context["can_capture"] = context["can_capture"] and _puede_capturar_evento(request.user, faena)
    retorno = context["list_url"]
    context["capture_url"] = _url_asistencia(reverse("captura_asistencia_faena", args=[faena.pk]), retorno)
    context["sequential_capture_url"] = _url_asistencia(reverse("captura_asistencia_secuencial_faena", args=[faena.pk]), retorno)
    context["estado_edit_url"] = reverse("editar_estado_evento", args=["faena", faena.pk]) if _puede_operar_evento(request.user, faena) else ""
    context["export_csv_url"] = reverse("exportar_participantes_faena_csv", args=[faena.pk])
    return render(request, "dashboard/control_asistencias_detalle.html", context)


@login_required
def control_asistencias_junta_detalle(request, junta_id):
    junta = get_object_or_404(Junta.objects.visibles_para(request.user).select_related("comite", "manzana"), pk=junta_id)
    context = _event_detail_context(junta, junta.asistencias.all().visibles_para(request.user), "Junta", junta.tema, request)
    context["admin_change_url"] = reverse("editar_junta_operativa", args=[junta.pk]) if _puede_operar_evento(request.user, junta) else ""
    context["can_capture"] = context["can_capture"] and _puede_capturar_evento(request.user, junta)
    retorno = context["list_url"]
    context["capture_url"] = _url_asistencia(reverse("captura_asistencia_junta", args=[junta.pk]), retorno)
    context["sequential_capture_url"] = _url_asistencia(reverse("captura_asistencia_secuencial_junta", args=[junta.pk]), retorno)
    context["estado_edit_url"] = reverse("editar_estado_evento", args=["junta", junta.pk]) if _puede_operar_evento(request.user, junta) else ""
    context["export_csv_url"] = reverse("exportar_participantes_junta_csv", args=[junta.pk])
    return render(request, "dashboard/control_asistencias_detalle.html", context)


@login_required
def exportar_participantes_faena_csv(request, faena_id):
    faena = get_object_or_404(Faena.objects.visibles_para(request.user).select_related("comite"), pk=faena_id)
    return _exportar_participantes_csv(faena, _filtrar_participantes(faena.registros.all().visibles_para(request.user), request.GET), "Faena", faena.descripcion)


@login_required
def exportar_participantes_junta_csv(request, junta_id):
    junta = get_object_or_404(Junta.objects.visibles_para(request.user).select_related("comite", "manzana"), pk=junta_id)
    return _exportar_participantes_csv(junta, _filtrar_participantes(junta.asistencias.all().visibles_para(request.user), request.GET), "Junta", junta.tema)


def _capture_config(event_kind):
    configs = {
        "faena": {
            "event_model": Faena,
            "relation": "registros",
            "event_type": "Faena",
            "description_attr": "descripcion",
            "status_choices": RegistroFaena.Estatus.choices,
            "detail_url": "control_asistencias_faena_detalle",
            "admin_change_url": "editar_faena_operativa",
            "capture_url": "captura_asistencia_faena",
            "sequential_capture_url": "captura_asistencia_secuencial_faena",
        },
        "junta": {
            "event_model": Junta,
            "relation": "asistencias",
            "event_type": "Junta",
            "description_attr": "tema",
            "status_choices": AsistenciaJunta.Estatus.choices,
            "detail_url": "control_asistencias_junta_detalle",
            "admin_change_url": "editar_junta_operativa",
            "capture_url": "captura_asistencia_junta",
            "sequential_capture_url": "captura_asistencia_secuencial_junta",
        },
    }
    return configs[event_kind]


def _update_attendance_records(request, registros, config):
    from apps.tesoreria.services import sincronizar_adeudo_asistencia
    updated = 0
    fila = request.POST.get("registro_fila")
    valid_statuses = {value for value, _label in config["status_choices"]}
    for registro in registros:
        if fila and str(registro.pk) != fila:
            continue
        prefix = f"registro_{registro.pk}"
        estatus = request.POST.get(f"{prefix}_estatus")
        if estatus not in valid_statuses:
            continue

        changed = False
        if registro.estatus != estatus:
            registro.estatus = estatus
            changed = True

        observaciones = request.POST.get(f"{prefix}_observaciones", "").strip()
        if registro.observaciones != observaciones:
            registro.observaciones = observaciones
            changed = True

        if isinstance(registro, (RegistroFaena, AsistenciaJunta)):
            campo_monto = f"{prefix}_monto_adeudo"
            if campo_monto in request.POST:
                try:
                    monto = forms.DecimalField(min_value=0, max_digits=10, decimal_places=2).clean(request.POST.get(campo_monto) or "0")
                except ValidationError:
                    raise ValidationError(f"{registro.ciudadano.nombre_completo}: escribe un adeudo válido, mayor o igual a cero, con máximo dos decimales.")
                if request.POST.get(f"{prefix}_genera_adeudo") == "on" and monto <= 0:
                    raise ValidationError(f"{registro.ciudadano.nombre_completo}: indica un importe mayor que cero para el adeudo.")
                if registro.monto_adeudo != monto or registro.genera_adeudo != (monto > 0):
                    registro.monto_adeudo = monto
                    registro.genera_adeudo = monto > 0
                    changed = True
        if isinstance(registro, AsistenciaJunta):
            asistio = estatus == AsistenciaJunta.Estatus.ASISTIO
            if registro.asistio != asistio:
                registro.asistio = asistio
                changed = True

        if changed:
            registro.save()
            updated += 1
        sincronizar_adeudo_asistencia(registro, usuario=request.user)
    return updated


def _capture_metrics(registros):
    total = registros.count()
    asistieron = registros.filter(estatus="ASISTIO").count()
    faltaron = registros.filter(estatus="FALTO").count()
    pendientes = registros.filter(estatus="PENDIENTE").count()
    registradas = total - pendientes
    cantidad_adeudos = registros.filter(genera_adeudo=True).count()
    monto_total_adeudos = registros.filter(genera_adeudo=True).aggregate(total=Sum("monto_adeudo"))["total"] or 0
    return {
        "total": total,
        "asistieron": asistieron,
        "faltaron": faltaron,
        "pendientes": pendientes,
        "registradas": registradas,
        "actual": registradas + 1 if pendientes else total,
        "porcentaje": round((registradas / total) * 100) if total else 0,
        "cantidad_adeudos": cantidad_adeudos,
        "monto_total_adeudos": f"{monto_total_adeudos:.2f}",
        "porcentaje_asistencia": round((asistieron / total) * 100) if total else 0,
    }


def _pending_records(event, relation, usuario=None):
    registros = getattr(event, relation).all()
    if usuario is not None:
        registros = registros.capturables_para(usuario)
    return registros.select_related("ciudadano").filter(estatus="PENDIENTE").order_by(
        "ciudadano__apellido_paterno", "ciudadano__apellido_materno", "ciudadano__nombre", "pk"
    )


def _serialize_record(registro):
    if not registro:
        return None
    return {"id": registro.pk, "nombre": registro.ciudadano.nombre_completo}


LAST_PENDING_PRESENTIAL_MESSAGE = (
    "Has llegado al último participante pendiente. "
    "Para evitar cerrar el pase de lista sin revisar los adeudos y la información final, "
    "este registro debe completarse desde Captura Normal."
)


def _normal_capture_url(event, config):
    return reverse(config["capture_url"], args=[event.pk])


def _capture_payload(event, config, usuario=None):
    registros = getattr(event, config["relation"]).all()
    if usuario is not None:
        registros = registros.capturables_para(usuario)
    metrics = _capture_metrics(registros)
    siguiente = None
    if metrics["pendientes"] > 1:
        siguiente = _pending_records(event, config["relation"], usuario).first()
    return {
        "ok": True,
        "metrics": metrics,
        "next_record": _serialize_record(siguiente),
        "completed": metrics["pendientes"] == 0,
        "requires_normal_capture": metrics["pendientes"] == 1,
        "normal_capture_url": _normal_capture_url(event, config),
        "last_pending_message": LAST_PENDING_PRESENTIAL_MESSAGE if metrics["pendientes"] == 1 else "",
    }


def _bloquear_asistencias_autorizadas(queryset):
    # PostgreSQL cannot lock a DISTINCT query. Keep authorization in a subquery
    # and lock only the actual participant rows, in a stable order.
    return queryset.model.objects.filter(
        pk__in=Subquery(queryset.order_by().values("pk"))
    ).select_related("ciudadano").order_by("pk").select_for_update(of=("self",))


def _json_capture_action(request, event, config):
    action = request.POST.get("action")
    record_id = request.POST.get("record_id")
    valid = {"asistio": "ASISTIO", "falto": "FALTO", "undo": "PENDIENTE"}
    if action not in valid or not record_id:
        return JsonResponse({"ok": False, "error": "Acción inválida."}, status=400)

    with transaction.atomic():
        type(event).objects.select_for_update().get(pk=event.pk)
        registros_locked = _bloquear_asistencias_autorizadas(getattr(event, config["relation"]).all().capturables_para(request.user))
        registro = get_object_or_404(registros_locked, pk=record_id)
        expected = request.POST.get("expected_status")
        if action in {"asistio", "falto"}:
            pendientes = registros_locked.filter(estatus="PENDIENTE").count()
            if pendientes <= 1 and registro.estatus == "PENDIENTE":
                return JsonResponse(
                    {
                        **_capture_payload(event, config, request.user),
                        "ok": False,
                        "error": LAST_PENDING_PRESENTIAL_MESSAGE,
                    },
                    status=409,
                )
        if action in {"asistio", "falto"} and registro.estatus != "PENDIENTE":
            return JsonResponse({"ok": False, "error": "Este registro ya fue actualizado.", **_capture_payload(event, config, request.user)}, status=409)
        if action == "undo" and expected and registro.estatus != expected:
            return JsonResponse({"ok": False, "error": "El registro cambió desde la última acción.", **_capture_payload(event, config, request.user)}, status=409)
        registro.estatus = valid[action]
        if isinstance(registro, AsistenciaJunta):
            registro.asistio = registro.estatus == AsistenciaJunta.Estatus.ASISTIO
        registro.save()
    payload = _capture_payload(event, config, request.user)
    payload.update({"updated_record": {"id": registro.pk, "estatus": registro.estatus}})
    return JsonResponse(payload)


def _captura_asistencia(request, event_kind, event_id):
    config = _capture_config(event_kind)
    event = get_object_or_404(
        config["event_model"].objects.visibles_para(request.user).select_related("comite", "manzana"), pk=event_id
    )
    if not _puede_capturar_evento(request.user, event):
        raise Http404
    if event.estado != event.Estados.PROGRAMADA:
        messages.error(request, "Solo se puede capturar asistencia en eventos programados.")
        return redirect(config["detail_url"], event.pk)
    registros_qs = getattr(event, config["relation"]).all().capturables_para(request.user).select_related("ciudadano").order_by(
        "estatus", "ciudadano__apellido_paterno", "ciudadano__apellido_materno", "ciudadano__nombre"
    )

    error_captura = ""
    if request.method == "POST":
        try:
            with transaction.atomic():
                # Serialize capture for the event, then lock only submitted rows.
                type(event).objects.select_for_update().get(pk=event.pk)
                ids = [int(m[1]) for key in request.POST if (m := re.fullmatch(r"registro_([0-9]{1,18})_estatus", key))]
                registros = list(_bloquear_asistencias_autorizadas(registros_qs.filter(pk__in=ids)))
                updated = _update_attendance_records(request, registros, config)
        except ValidationError as exc:
            error_captura = " ".join(exc.messages)
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"ok": False, "error": error_captura}, status=400)
        else:
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"ok": True, "updated": updated, "metrics": _capture_metrics(registros_qs)})
            messages.success(request, f"Se guardaron {updated} cambios de asistencia y se sincronizaron los adeudos con Tesorería.")
            destino = reverse(config["capture_url"], args=[event.pk])
            if request.GET.get("return_to"):
                destino = _url_asistencia(destino, _retorno_asistencias(request))
            return redirect(destino)

    context = _event_detail_context(
        event,
        getattr(event, config["relation"]).all().capturables_para(request.user),
        config["event_type"],
        getattr(event, config["description_attr"]),
    )
    context.update(
        {
            "participantes": registros_qs,
            "status_choices": config["status_choices"],
            "list_url": _retorno_asistencias(request),
            "detail_url": _url_asistencia(reverse(config["detail_url"], args=[event.pk]), _retorno_asistencias(request)),
            "admin_change_url": reverse(config["admin_change_url"], args=[event.pk]) if _puede_operar_evento(request.user, event) else "",
            "capture_url": reverse(config["capture_url"], args=[event.pk]),
            "sequential_capture_url": reverse(config["sequential_capture_url"], args=[event.pk]),
            "estado_edit_url": reverse("editar_estado_evento", args=[event_kind, event.pk]) if _puede_operar_evento(request.user, event) else "",
        }
    )
    context["error_captura"] = error_captura
    return render(request, "dashboard/captura_asistencia.html", context, status=400 if error_captura else 200)


def _captura_asistencia_secuencial(request, event_kind, event_id):
    config = _capture_config(event_kind)
    event = get_object_or_404(
        config["event_model"].objects.visibles_para(request.user).select_related("comite", "manzana"), pk=event_id
    )
    if not _puede_capturar_evento(request.user, event):
        raise Http404
    if event.estado != event.Estados.PROGRAMADA:
        if request.method == "POST":
            return JsonResponse({"ok": False, "error": "Solo se puede capturar asistencia en eventos programados."}, status=403)
        messages.error(request, "Solo se puede capturar asistencia en eventos programados.")
        return redirect(config["detail_url"], event.pk)

    if request.method == "POST":
        return _json_capture_action(request, event, config)

    context = _event_detail_context(
        event,
        getattr(event, config["relation"]).all().capturables_para(request.user),
        config["event_type"],
        getattr(event, config["description_attr"]),
    )
    payload = _capture_payload(event, config, request.user)
    context.update(
        {
            "current_record": payload["next_record"],
            "capture_metrics": payload["metrics"],
            "requires_normal_capture": payload["requires_normal_capture"],
            "normal_capture_url": payload["normal_capture_url"],
            "last_pending_message": payload["last_pending_message"],
            "list_url": _retorno_asistencias(request),
            "detail_url": _url_asistencia(reverse(config["detail_url"], args=[event.pk]), _retorno_asistencias(request)),
            "admin_change_url": reverse(config["admin_change_url"], args=[event.pk]) if _puede_operar_evento(request.user, event) else "",
            "capture_url": reverse(config["sequential_capture_url"], args=[event.pk]),
            "bulk_capture_url": _url_asistencia(reverse(config["capture_url"], args=[event.pk]), _retorno_asistencias(request)),
            "estado_edit_url": reverse("editar_estado_evento", args=[event_kind, event.pk]) if _puede_operar_evento(request.user, event) else "",
        }
    )
    return render(request, "dashboard/captura_asistencia_secuencial.html", context)


@login_required
def captura_asistencia_faena(request, faena_id):
    return _captura_asistencia(request, "faena", faena_id)


@login_required
def captura_asistencia_junta(request, junta_id):
    return _captura_asistencia(request, "junta", junta_id)


@login_required
def captura_asistencia_secuencial_faena(request, faena_id):
    return _captura_asistencia_secuencial(request, "faena", faena_id)


@login_required
def captura_asistencia_secuencial_junta(request, junta_id):
    return _captura_asistencia_secuencial(request, "junta", junta_id)


@login_required
def editar_estado_evento(request, event_kind, event_id):
    configs = {
        "faena": (Faena, "Faena", "descripcion", "control_asistencias_faena_detalle"),
        "junta": (Junta, "Junta", "tema", "control_asistencias_junta_detalle"),
    }
    if event_kind not in configs:
        return redirect("control_asistencias")

    model, event_type, description_attr, detail_url = configs[event_kind]
    event = get_object_or_404(model.objects.visibles_para(request.user).select_related("comite"), pk=event_id)
    if not _puede_operar_evento(request.user, event):
        raise Http404
    form = EstadoEventoForm(
        request.POST or None,
        initial={"estado": event.estado},
        choices=model.Estados.choices,
    )
    if request.method == "POST" and form.is_valid():
        nuevo_estado = form.cleaned_data["estado"]
        total_registros = getattr(event, "registros", getattr(event, "asistencias", None)).count()
        if nuevo_estado == model.Estados.REALIZADA and total_registros == 0:
            messages.error(request, "No se puede marcar como realizada sin registros generados.")
        else:
            event.estado = nuevo_estado
            event.save(update_fields=["estado", "updated_at"])
            messages.success(request, f"Se actualizó el estado de {event_type.lower()}.")
            return redirect(detail_url, event.pk)

    return render(request, "dashboard/editar_estado_evento.html", {
        "form": form,
        "event": event,
        "event_type": event_type,
        "description": getattr(event, description_attr),
        "cancel_url": reverse(detail_url, args=[event.pk]),
    })


@login_required
def perfil_ciudadano(request, pk):
    from .expediente import (
        obtener_abonos_ciudadano, obtener_asistencias_ciudadano,
        obtener_obligaciones_ciudadano, obtener_resumen_ciudadano, paginar, puede_ver_finanzas,
    )
    ciudadano = get_object_or_404(Ciudadano.objects.visibles_para(request.user).select_related("toma", "manzana", "manzana__responsable"), pk=pk)
    ver_finanzas = puede_ver_finanzas(request.user)
    return_to = retorno_ciudadano(request)
    from .ciudadanos import ORIGENES_EXPEDIENTE
    origen = ORIGENES_EXPEDIENTE[resolve(urlsplit(return_to).path).url_name]
    filtros = HistorialCiudadanoForm(request.GET)
    valido = filtros.is_valid()
    desde = filtros.cleaned_data.get("desde")
    hasta = filtros.cleaned_data.get("hasta")
    tipo = request.GET.get("tipo", "")
    estado = request.GET.get("estado", "")
    asistencias = obtener_asistencias_ciudadano(ciudadano, request.user)
    obligaciones = obtener_obligaciones_ciudadano(ciudadano, usuario=request.user) if ver_finanzas else ObligacionCiudadano.objects.none()
    abonos = obtener_abonos_ciudadano(ciudadano, usuario=request.user) if ver_finanzas else Abono.objects.none()
    hay_asistencias = bool(asistencias)
    hay_obligaciones = obligaciones.exists()
    hay_abonos = abonos.exists()
    asistencias = [a for a in asistencias if valido and (not tipo or a["tipo"] == tipo) and (not estado or a["codigo_estado"] == estado) and (not desde or a["fecha"] >= desde) and (not hasta or a["fecha"] <= hasta)]
    def filtrar(qs, fecha, tipo_fila, estado_campo):
        if not valido or (tipo and tipo != tipo_fila):
            return qs.none()
        if desde:
            qs = qs.filter(**{fecha + "__gte": desde})
        if hasta:
            qs = qs.filter(**{fecha + "__lte": hasta})
        if estado:
            qs = qs.filter(**{estado_campo: estado})
        return qs
    obligaciones = filtrar(obligaciones, "concepto__fecha", "Obligación", "estado")
    abonos = filtrar(abonos, "fecha", "Abono", "obligacion__estado")
    movimientos = []
    hay_movimientos = False
    if ver_finanzas:
        for manager, etiqueta, permiso in ((limitar_finanzas(ciudadano.pagos.all(), request.user), "Pago", "pago"), (limitar_finanzas(ciudadano.cooperaciones.all(), request.user), "Cooperación", "cooperacion")):
            if ver_finanzas:
                hay_movimientos = hay_movimientos or manager.exists()
                for mov in manager.all():
                    if valido and (not tipo or tipo == etiqueta) and (not estado or estado == "REGISTRADO") and (not desde or mov.fecha >= desde) and (not hasta or mov.fecha <= hasta):
                        movimientos.append({"tipo": etiqueta, "concepto": mov.concepto, "fecha": mov.fecha, "registro": mov.created_at, "monto": mov.monto})
    movimientos.sort(key=lambda x: (x["fecha"], x["registro"]), reverse=True)
    cambios = ciudadano.cambios_estado.select_related("usuario")
    hay_cambios = cambios.exists()
    cambios = filtrar(cambios, "fecha", "Estado", "activo") if not estado else cambios
    if estado in {"ACTIVO", "INACTIVO"}:
        if valido and (not tipo or tipo == "Estado"):
            cambios = cambios.filter(activo=estado == "ACTIVO")
            if desde:
                cambios = cambios.filter(fecha__gte=desde)
            if hasta:
                cambios = cambios.filter(fecha__lte=hasta)
        else:
            cambios = cambios.none()
    elif estado:
        cambios = cambios.none()
    paginas = {
        "obligaciones_page": paginar(obligaciones, request, "obligaciones_page"),
        "abonos_page": paginar(abonos, request, "abonos_page"),
        "asistencias_page": paginar(asistencias, request, "asistencias_page"),
        "movimientos_page": paginar(movimientos, request, "movimientos_page"),
        "cambios_page": paginar(cambios, request, "cambios_page"),
        "cambios_manzana_page": paginar(ciudadano.cambios_manzana.select_related("anterior", "nueva", "usuario"), request, "cambios_manzana_page"),
    }
    for parametro, pagina in paginas.items():
        params = request.GET.copy()
        params["return_to"] = return_to
        pagina.previous_querystring = ""
        pagina.next_querystring = ""
        if pagina.has_previous():
            params[parametro] = pagina.previous_page_number()
            pagina.previous_querystring = params.urlencode()
        if pagina.has_next():
            params[parametro] = pagina.next_page_number()
            pagina.next_querystring = params.urlencode()
    return render(request, "dashboard/perfil_ciudadano.html", {
        **paginas, "ciudadano": ciudadano, "return_to": return_to, "origen": origen,
        "resumen": obtener_resumen_ciudadano(ciudadano, request.user), "puede_ver_finanzas": ver_finanzas,
        "puede_editar": _puede_modificar_padron(request.user, "change") and permiso_global_de_modelo(request.user, "core.view_ciudadano"),
        "puede_eliminar": puede_eliminar_ciudadano(request.user), "filtros_historial": filtros,
        "hay_asistencias": hay_asistencias, "hay_obligaciones": hay_obligaciones, "hay_abonos": hay_abonos, "hay_cambios": hay_cambios,
        "hay_filtros": bool(desde or hasta or tipo or estado) or not valido, "hay_movimientos": hay_movimientos,
    })

from apps.comites.models import Comite
from apps.tesoreria.forms import AbonoForm, ConceptoTesoreriaForm
from apps.tesoreria.models import Abono, ConceptoTesoreria, ObligacionCiudadano


def _can_modify_tesoreria(user, concepto=None):
    if _manzanas_responsables(user) and not user.is_superuser:
        return False
    return puede_operar_finanzas(user, concepto.comite_id if concepto is not None else None)


def _can_delete_tesoreria(user, concepto):
    return comites_financieros(
        user, escritura=True, incluir_cargo_central=False,
    ).filter(pk=concepto.comite_id).exists()


def _filtros_tesoreria(params):
    return {
        "q": params.get("q", "").strip(),
        "naturaleza": params.get("naturaleza", "todos"),
        "alcance": params.get("alcance", "todos"),
        "manzana": params.get("manzana", "todas"),
        "mes": params.get("mes", "todos"),
        "anio": params.get("anio", "todos"),
        "estado": params.get("estado", "todos"),
        "comite": params.get("comite", "todos"),
    }


def _etiqueta_estado_general(estado):
    return {"SIN_GENERAR": "Sin generar", "CON_PENDIENTES": "Con pendientes", "COMPLETADO": "Completado"}[estado]


def _metricas_conceptos(conceptos, usuario=None):
    concepto_ids = conceptos.order_by().values("pk")
    obligaciones = ObligacionCiudadano.objects.filter(concepto_id__in=Subquery(concepto_ids))
    if usuario is not None:
        obligaciones = limitar_finanzas(obligaciones, usuario, "concepto__comite_id")
    datos = obligaciones.aggregate(
        total_asignado=Sum("monto_asignado", filter=~Q(estado=ObligacionCiudadano.Estados.CANCELADO)),
        pagadas=Count("pk", filter=Q(estado=ObligacionCiudadano.Estados.PAGADO)),
        pendientes=Count("pk", filter=Q(estado=ObligacionCiudadano.Estados.PENDIENTE)),
    )
    asignado = datos["total_asignado"] or Decimal("0.00")
    abonado = Abono.objects.vigentes().filter(
        obligacion_id__in=Subquery(obligaciones.values("pk")),
        obligacion__estado__in=[ObligacionCiudadano.Estados.PENDIENTE, ObligacionCiudadano.Estados.PAGADO],
    ).aggregate(total=Sum("monto"))["total"] or Decimal("0.00")
    aplicables = (datos["pagadas"] or 0) + (datos["pendientes"] or 0)
    return {
        "total_asignado": asignado,
        "total_abonado": abonado,
        "saldo_pendiente": max(asignado - abonado, Decimal("0.00")),
        "ciudadanos_pendientes": obligaciones.filter(
            estado=ObligacionCiudadano.Estados.PENDIENTE,
        ).values("ciudadano_id").distinct().count(),
        "porcentaje_cumplimiento": round(((datos["pagadas"] or 0) / aplicables) * 100, 1) if aplicables else 0,
    }


@login_required
@acceso_financiero_requerido
def tesoreria_operativa(request):
    conceptos_qs = conceptos_filtrados(request.GET, usuario=request.user, queryset=limitar_finanzas(ConceptoTesoreria.objects.all(), request.user))
    metricas = _metricas_conceptos(conceptos_qs, request.user)
    pagos_page = Paginator(
        conceptos_qs.filter(naturaleza=ConceptoTesoreria.Naturalezas.PAGO), 3,
    ).get_page(request.GET.get("pagina_conceptos"))
    cooperaciones_page = Paginator(
        conceptos_qs.filter(naturaleza=ConceptoTesoreria.Naturalezas.COOPERACION), 3,
    ).get_page(request.GET.get("pagina_cooperaciones"))

    def preparar_pagina(page, parametro):
        page.previous_querystring = _page_querystring(request, parametro, page.previous_page_number()) if page.has_previous() else ""
        page.next_querystring = _page_querystring(request, parametro, page.next_page_number()) if page.has_next() else ""
        page.neighbors = []
        for number in range(max(1, page.number - 1), min(page.paginator.num_pages, page.number + 1) + 1):
            page.neighbors.append({
                "number": number,
                "querystring": _page_querystring(request, parametro, number),
                "current": number == page.number,
            })
        return page

    preparar_pagina(pagos_page, "pagina_conceptos")
    preparar_pagina(cooperaciones_page, "pagina_cooperaciones")
    export_params = request.GET.copy()
    for parametro in ("page", "pagina_conceptos", "pagina_cooperaciones"):
        export_params.pop(parametro, None)
    filtros = _filtros_tesoreria(request.GET)
    for concepto in chain(pagos_page.object_list, cooperaciones_page.object_list):
        concepto.puede_modificar = _can_modify_tesoreria(request.user, concepto)
    filtros_base = _filtros_tesoreria({})
    hay_filtros = filtros != filtros_base
    context = {
        "pagos_page": pagos_page, "cooperaciones_page": cooperaciones_page,
        "metricas": metricas, "filtros": filtros, "hay_filtros": hay_filtros,
        "filtros_avanzados": any(filtros[campo] != filtros_base[campo]
                                 for campo in ("naturaleza", "alcance", "manzana", "mes", "anio", "comite")),
        "meses": MESES,
        "anios": limitar_finanzas(ConceptoTesoreria.objects.all(), request.user).dates("fecha", "year", order="DESC"),
        "comites": comites_financieros(request.user), "manzanas": Manzana.objects.order_by("nombre"),
        "can_modify": _can_modify_tesoreria(request.user),
        "can_abonar": puede_operar_finanzas(request.user) and not es_delegado_operativo(request.user),
        "hay_conceptos": limitar_finanzas(ConceptoTesoreria.objects.all(), request.user).exists(),
        "export_querystring": export_params.urlencode(),
        "manzana_activa": Manzana.objects.filter(pk=filtros["manzana"]).first() if filtros["manzana"].isdigit() else None,
    }
    template = "dashboard/partials/_conceptos_paginados.html" if request.headers.get("X-Requested-With") == "XMLHttpRequest" else "dashboard/tesoreria.html"
    return render(request, template, context)


@login_required
@acceso_financiero_requerido
def exportar_tesoreria_csv(request):
    conceptos = conceptos_filtrados(request.GET, usuario=request.user, queryset=limitar_finanzas(ConceptoTesoreria.objects.all(), request.user))
    partes = ["tesoreria"]
    naturaleza = request.GET.get("naturaleza")
    if naturaleza in dict(ConceptoTesoreria.Naturalezas.choices):
        partes.append(dict(ConceptoTesoreria.Naturalezas.choices)[naturaleza].lower())
    if request.GET.get("manzana", "").isdigit():
        manzana = Manzana.objects.filter(pk=request.GET["manzana"]).first()
        if manzana: partes.append(str(manzana))
    nombre = slugify("_".join(partes))[:80] or "tesoreria"
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{nombre}_{timezone.localdate().isoformat()}.csv"'
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow(["ID", "Naturaleza", "Concepto", "Descripción", "Comité", "Alcance", "Manzana", "Fecha", "Año del periodo", "Monto base", "Obligaciones totales", "Pagadas", "Pendientes", "Canceladas", "Total asignado", "Total abonado", "Saldo pendiente", "Estado general", "Registrado por", "Fecha de registro"])
    for c in conceptos.iterator():
        writer.writerow([c.pk, c.get_naturaleza_display(), c.concepto, c.descripcion or "", c.comite.nombre,
            c.get_alcance_display(), str(c.manzana) if c.manzana_id else "Sin asignar", c.fecha.isoformat(),
            c.anio_periodo or c.fecha.year, c.monto_individual, c.cantidad_obligaciones, c.cantidad_pagada,
            c.cantidad_pendiente, c.cantidad_cancelada, c.total_asignado, c.total_abonado,
            c.saldo_pendiente, _etiqueta_estado_general(c.estado_general),
            c.creado_por.get_username() if c.creado_por else "Autor no registrado", c.created_at.isoformat()])
    return response


def _pagina_aportaciones(request, queryset, parametro, cantidad):
    pagina = Paginator(queryset, cantidad).get_page(request.GET.get(parametro))
    pagina.previous_querystring = _page_querystring(request, parametro, pagina.previous_page_number()) if pagina.has_previous() else ""
    pagina.next_querystring = _page_querystring(request, parametro, pagina.next_page_number()) if pagina.has_next() else ""
    return pagina


def _filtros_aportaciones(params):
    return {
        "mes": params.get("mes", "todos"), "anio": params.get("anio", "todos"),
        "naturaleza": params.get("naturaleza", "todos"), "alcance": params.get("alcance", "todos"),
        "manzana": params.get("manzana", "todas"), "comite": params.get("comite", "todos"),
        "concepto": params.get("concepto", "").strip(), "ciudadano": params.get("ciudadano", "").strip(),
    }


def _opcion_entera(valor, *, permitidos, predeterminado):
    """Devuelve solamente límites conocidos para evitar cargas arbitrarias."""
    try:
        numero = int(valor)
    except (TypeError, ValueError):
        return predeterminado
    return numero if numero in permitidos else predeterminado


def _opcion(valor, *, permitidos, predeterminado):
    return valor if valor in permitidos else predeterminado


def _campos_contexto_aportaciones(filtros, controles, *, excluir=()):
    """Campos GET validados que un formulario local puede reenviar con seguridad."""
    campos = {**filtros, **controles}
    return [
        {"name": nombre, "value": valor}
        for nombre, valor in campos.items()
        if nombre not in excluir and valor not in (None, "")
    ]


def _resumen_territorial(base, filtros, incluir_inactivas, orden):
    """Combina territorios seleccionados con agregados SQL, sin consultas por fila."""
    alcance = filtros["alcance"]
    manzana_seleccionada = filtros["manzana"]
    mostrar_manzanas = alcance != ConceptoTesoreria.Alcances.GENERAL
    mostrar_general = (
        alcance != ConceptoTesoreria.Alcances.MANZANA
        and not manzana_seleccionada.isdigit()
    )

    manzanas_qs = Manzana.objects.none()
    if mostrar_manzanas:
        manzanas_qs = Manzana.objects.all()
        if manzana_seleccionada.isdigit():
            manzanas_qs = manzanas_qs.filter(pk=int(manzana_seleccionada))
        elif not incluir_inactivas:
            manzanas_qs = manzanas_qs.filter(activa=True)
    manzanas = list(manzanas_qs.order_by("nombre", "pk"))

    agregados = base.filter(
        obligacion__concepto__alcance=ConceptoTesoreria.Alcances.MANZANA,
        obligacion__concepto__manzana_id__in=[manzana.pk for manzana in manzanas],
    ).values("obligacion__concepto__manzana_id").annotate(
        total_recibido=Sum("monto"), cantidad_abonos=Count("pk"),
        ciudadanos_distintos=Count("obligacion__ciudadano_id", distinct=True),
        ultimo_movimiento=Max("fecha"),
    )
    por_id = {fila["obligacion__concepto__manzana_id"]: fila for fila in agregados}
    filas = []
    for manzana in manzanas:
        agregado = por_id.get(manzana.pk, {})
        total = agregado.get("total_recibido") or Decimal("0.00")
        ciudadanos = agregado.get("ciudadanos_distintos") or 0
        filas.append({
            "key": ("manzana", manzana.pk), "manzana_id": manzana.pk,
            "nombre": manzana.nombre, "activa": manzana.activa,
            "total_recibido": total,
            "cantidad_abonos": agregado.get("cantidad_abonos") or 0,
            "ciudadanos_distintos": ciudadanos,
            "promedio_participante": total / ciudadanos if ciudadanos else Decimal("0.00"),
            "ultimo_movimiento": agregado.get("ultimo_movimiento"),
        })

    ordenes = {
        "monto": lambda fila: (-fila["total_recibido"], fila["nombre"].casefold(), fila["manzana_id"]),
        "ciudadanos": lambda fila: (-fila["ciudadanos_distintos"], -fila["total_recibido"], fila["nombre"].casefold(), fila["manzana_id"]),
        "movimientos": lambda fila: (-fila["cantidad_abonos"], -fila["total_recibido"], fila["nombre"].casefold(), fila["manzana_id"]),
        "nombre": lambda fila: (fila["nombre"].casefold(), fila["manzana_id"]),
    }
    filas.sort(key=ordenes[orden])

    general = None
    if mostrar_general:
        datos = base.filter(
            obligacion__concepto__alcance=ConceptoTesoreria.Alcances.GENERAL,
        ).aggregate(
            total_recibido=Sum("monto"), cantidad_abonos=Count("pk"),
            ciudadanos_distintos=Count("obligacion__ciudadano_id", distinct=True),
            ultimo_movimiento=Max("fecha"),
        )
        total = datos["total_recibido"] or Decimal("0.00")
        ciudadanos = datos["ciudadanos_distintos"] or 0
        general = {
            "key": ("general", None), "nombre": "Toda la comunidad", "activa": True,
            **datos, "total_recibido": total,
            "promedio_participante": total / ciudadanos if ciudadanos else Decimal("0.00"),
        }
    return filas, general


def _querystring_sin_pagina(params, **cambios):
    copia = params.copy()
    copia.pop("pagina", None)
    for clave, valor in cambios.items():
        copia[clave] = valor
    return copia.urlencode()


@login_required
@acceso_financiero_requerido
def buscar_aportaciones(request):
    """Coordina la búsqueda SSR y su respuesta parcial progresiva."""
    manzanas = list(Manzana.objects.order_by("nombre"))
    comites = list(comites_financieros(request.user).order_by("nombre"))
    anios = {fecha.year for fecha in limitar_finanzas(Abono.objects.all(), request.user, "obligacion__concepto__comite_id").dates("fecha", "year", order="DESC")}
    if request.GET.get("anio", "").isdigit():
        anios.add(int(request.GET["anio"]))
    datos = request.GET.copy()
    datos.setdefault("mes", "todos"); datos.setdefault("anio", "todos")
    datos.setdefault("naturaleza", "todos"); datos.setdefault("alcance", "todos")
    datos.setdefault("manzana", "todas"); datos.setdefault("comite", "todos")
    datos.setdefault("estado", "todos"); datos.setdefault("orden", "reciente")
    datos.setdefault("por_pagina", "25")
    form = BuscarAportacionesForm(
        datos, anios=sorted(anios, reverse=True), manzanas=manzanas,
        comites=comites, meses=MESES,
    )
    filtros = form.cleaned_data if form.is_valid() else {}
    movimientos = buscar_movimientos_aportaciones(filtros, queryset=limitar_finanzas(Abono.objects.all(), request.user, "obligacion__concepto__comite_id")) if form.is_valid() else Abono.objects.none()
    total = movimientos.count()
    por_pagina = int(filtros.get("por_pagina") or 25) if form.is_valid() else 25
    pagina = Paginator(movimientos, por_pagina).get_page(request.GET.get("pagina"))
    params = request.GET.copy(); params.pop("pagina", None)
    etiquetas = []
    if filtros.get("anio") and filtros["anio"] != "todos": etiquetas.append(f"Año {filtros['anio']}")
    if filtros.get("mes") and filtros["mes"] != "todos": etiquetas.append(dict((str(v), n) for v, n in MESES).get(filtros["mes"], filtros["mes"]))
    if filtros.get("naturaleza") in dict(ConceptoTesoreria.Naturalezas.choices): etiquetas.append(dict(ConceptoTesoreria.Naturalezas.choices)[filtros["naturaleza"]])
    if filtros.get("manzana") and filtros["manzana"] != "todas": etiquetas.append(next((str(m) for m in manzanas if str(m.pk) == filtros["manzana"]), ""))
    if filtros.get("concepto"): etiquetas.append(f"Concepto: {filtros['concepto']}")
    if filtros.get("estado") in dict(ObligacionCiudadano.Estados.choices): etiquetas.append(dict(ObligacionCiudadano.Estados.choices)[filtros["estado"]])
    if filtros.get("fecha_inicial"): etiquetas.append(f"Desde {filtros['fecha_inicial'].strftime('%d/%m/%Y')}")
    if filtros.get("fecha_final"): etiquetas.append(f"Hasta {filtros['fecha_final'].strftime('%d/%m/%Y')}")
    if filtros.get("importe_minimo") is not None: etiquetas.append(f"Importe desde ${filtros['importe_minimo']:.2f}")
    if filtros.get("importe_maximo") is not None: etiquetas.append(f"Importe hasta ${filtros['importe_maximo']:.2f}")
    resumen_params = {
        k: request.GET[k] for k in ("mes", "anio", "naturaleza", "alcance", "manzana", "comite", "concepto")
        if request.GET.get(k) not in (None, "", "todos", "todas")
    }
    contexto = {
        "form": form, "pagina": pagina, "cantidad_resultados": total,
        "etiquetas_contexto": [e for e in etiquetas if e], "texto_busqueda": filtros.get("q", ""),
        "hay_parametros": any(k not in {"orden", "por_pagina"} for k in request.GET),
        "querystring": params.urlencode(),
        "previous_querystring": _querystring_sin_pagina(request.GET, pagina=pagina.previous_page_number()) if pagina.has_previous() else "",
        "next_querystring": _querystring_sin_pagina(request.GET, pagina=pagina.next_page_number()) if pagina.has_next() else "",
        "resumen_querystring": urlencode(resumen_params),
    }
    if request.headers.get("HX-Request") == "true" or request.GET.get("parcial") == "1":
        return render(request, "dashboard/partials/buscar_aportaciones_resultados.html", contexto)
    return render(request, "dashboard/buscar_aportaciones.html", contexto)


@login_required
@acceso_financiero_requerido
def resumen_aportaciones(request):
    opciones_limite_ciudadanos = (5, 10, 20, 50, 100)
    opciones_limite_movimientos = (5, 10, 20, 25, 50, 100)
    opciones_orden_ciudadanos = (
        ("monto", "Mayor monto aportado"),
        ("movimientos", "Mayor cantidad de aportaciones"),
        ("reciente", "Aportación más reciente"),
    )
    opciones_orden_manzanas = (
        ("monto", "Mayor monto recibido"), ("ciudadanos", "Más ciudadanos"),
        ("movimientos", "Más movimientos"), ("nombre", "Nombre de manzana"),
    )
    ciudadanos_por_pagina = _opcion_entera(
        request.GET.get("ciudadanos_por_pagina", request.GET.get("limite_ciudadanos")),
        permitidos=opciones_limite_ciudadanos, predeterminado=10,
    )
    movimientos_por_pagina = _opcion_entera(
        request.GET.get("movimientos_por_pagina", request.GET.get("limite_movimientos")),
        permitidos=opciones_limite_movimientos, predeterminado=5,
    )
    orden_ciudadanos = _opcion(
        request.GET.get("orden_ciudadanos"),
        permitidos={valor for valor, _ in opciones_orden_ciudadanos}, predeterminado="monto",
    )
    orden_manzanas = _opcion(
        request.GET.get("orden_manzanas"),
        permitidos={valor for valor, _ in opciones_orden_manzanas}, predeterminado="monto",
    )
    incluir_inactivas = _opcion(
        request.GET.get("incluir_manzanas_inactivas"), permitidos={"0", "1"}, predeterminado="0",
    ) == "1"
    base = abonos_filtrados(request.GET, queryset=limitar_finanzas(Abono.objects.all(), request.user, "obligacion__concepto__comite_id"))
    dinero = DecimalField(max_digits=14, decimal_places=2)
    cero = Value(Decimal("0.00"), output_field=dinero)
    metricas = base.aggregate(
        total_recibido=Coalesce(Sum("monto"), cero),
        pagos_recibidos=Coalesce(Sum("monto", filter=Q(obligacion__concepto__naturaleza=ConceptoTesoreria.Naturalezas.PAGO)), cero),
        cooperaciones_recibidas=Coalesce(Sum("monto", filter=Q(obligacion__concepto__naturaleza=ConceptoTesoreria.Naturalezas.COOPERACION)), cero),
        ciudadanos_con_aportaciones=Count("obligacion__ciudadano", distinct=True),
    )
    por_concepto = base.values(
        "obligacion__concepto_id", "obligacion__concepto__concepto", "obligacion__concepto__naturaleza",
        "obligacion__concepto__comite__nombre", "obligacion__concepto__alcance", "obligacion__concepto__manzana__nombre",
    ).annotate(
        total_recibido=Coalesce(Sum("monto"), cero), cantidad_abonos=Count("pk"),
        ciudadanos_distintos=Count("obligacion__ciudadano", distinct=True), ultimo_movimiento=Max("fecha"),
    ).order_by("-total_recibido", "obligacion__concepto__concepto")
    mayores_qs = base.values(
        "obligacion__ciudadano_id", "obligacion__ciudadano__nombre", "obligacion__ciudadano__apellido_paterno",
        "obligacion__ciudadano__apellido_materno", "obligacion__ciudadano__manzana__nombre",
    ).annotate(
        total_abonado=Coalesce(Sum("monto"), cero), cantidad_aportaciones=Count("pk"), ultima_aportacion=Max("fecha"),
    )
    ordenes_ciudadanos = {
        "monto": ("-total_abonado", "-cantidad_aportaciones", "obligacion__ciudadano__nombre", "obligacion__ciudadano_id"),
        "movimientos": ("-cantidad_aportaciones", "-total_abonado", "obligacion__ciudadano__nombre", "obligacion__ciudadano_id"),
        "reciente": ("-ultima_aportacion", "-total_abonado", "obligacion__ciudadano_id"),
    }
    mayores_qs = mayores_qs.order_by(*ordenes_ciudadanos[orden_ciudadanos])
    movimientos_qs = base.select_related("creado_por",
        "obligacion__ciudadano", "obligacion__ciudadano__manzana", "obligacion__concepto",
        "obligacion__concepto__manzana", "obligacion__concepto__comite",
    ).order_by("-fecha", "-created_at", "-pk")
    ultimo_movimiento_id = movimientos_qs.values_list("pk", flat=True).first()
    ciudadanos_page = Paginator(mayores_qs, ciudadanos_por_pagina).get_page(
        request.GET.get("ciudadanos_pagina")
    )
    movimientos_page = Paginator(movimientos_qs, movimientos_por_pagina).get_page(
        request.GET.get("movimientos_pagina")
    )
    mayores = list(ciudadanos_page.object_list)
    movimientos = list(movimientos_page.object_list)
    filtros = _filtros_aportaciones(request.GET)
    controles = {
        "ciudadanos_por_pagina": ciudadanos_por_pagina,
        "orden_ciudadanos": orden_ciudadanos,
        "movimientos_por_pagina": movimientos_por_pagina,
        "orden_manzanas": orden_manzanas,
        "incluir_manzanas_inactivas": "1" if incluir_inactivas else "0",
        "resumen": _opcion(request.GET.get("resumen"), permitidos={"conceptos", "manzanas", "ciudadanos"}, predeterminado="conceptos"),
        "concepto_indice": max(1, _opcion_entera(request.GET.get("concepto_indice"), permitidos=range(1, max(por_concepto.count(), 1) + 1), predeterminado=1)),
    }
    por_manzana, fila_general = _resumen_territorial(base, filtros, incluir_inactivas, orden_manzanas)
    monto_ciudadanos_visible = sum((fila["total_abonado"] for fila in mayores), Decimal("0.00"))
    aportaciones_ciudadanos_visibles = sum(fila["cantidad_aportaciones"] for fila in mayores)
    monto_movimientos_visible = sum((abono.monto for abono in movimientos), Decimal("0.00"))
    export_params = request.GET.copy()
    for parametro in ("page", "conceptos_page", "ciudadanos_pagina", "movimientos_pagina", *controles, "limite_ciudadanos", "limite_movimientos"):
        export_params.pop(parametro, None)
    buscar_params = {
        k: v for k, v in filtros.items()
        if k in {"mes", "anio", "naturaleza", "alcance", "manzana", "comite", "concepto"}
        and v not in ("", "todos", "todas")
    }
    if filtros["ciudadano"]:
        buscar_params["q"] = filtros["ciudadano"]
    params_retorno = {**{k: v for k, v in filtros.items() if v not in ("", "todos", "todas")}, **controles}
    return_to = f"{reverse('resumen_aportaciones')}?{urlencode(params_retorno)}"
    etiquetas_contexto = []
    if filtros["anio"].isdigit(): etiquetas_contexto.append(f"Año {filtros['anio']}")
    if filtros["mes"].isdigit() and 1 <= int(filtros["mes"]) <= 12: etiquetas_contexto.append(MESES[int(filtros["mes"]) - 1][1])
    if filtros["naturaleza"] in dict(ConceptoTesoreria.Naturalezas.choices):
        etiquetas_contexto.append("Pagos" if filtros["naturaleza"] == "PAGO" else "Cooperaciones")
    if filtros["alcance"] in dict(ConceptoTesoreria.Alcances.choices): etiquetas_contexto.append(dict(ConceptoTesoreria.Alcances.choices)[filtros["alcance"]])
    manzana_contexto = Manzana.objects.filter(pk=filtros["manzana"]).first() if filtros["manzana"].isdigit() else None
    comite_contexto = comites_financieros(request.user).filter(pk=filtros["comite"]).first() if filtros["comite"].isdigit() else None
    if manzana_contexto: etiquetas_contexto.append(str(manzana_contexto))
    if comite_contexto: etiquetas_contexto.append(comite_contexto.nombre)
    if filtros["concepto"]: etiquetas_contexto.append(f"Concepto: {filtros['concepto']}")
    if filtros["ciudadano"]: etiquetas_contexto.append(f"Ciudadano: {filtros['ciudadano']}")
    # El resumen por concepto es una agregación compacta: no carga obligaciones ni
    # ciudadanos individuales y permite recorrer el conjunto sin consultas N+1.
    conceptos_resumen = list(por_concepto)
    # El objetivo financiero procede de las mismas obligaciones que alimentan
    # las tarjetas de Tesorería. Se obtiene en una sola consulta agrupada para
    # que la visualización no introduzca accesos por concepto (N+1).
    objetivos = limitar_finanzas(ObligacionCiudadano.objects.filter(
        concepto_id__in=[fila["obligacion__concepto_id"] for fila in conceptos_resumen],
    ), request.user, "concepto__comite_id").exclude(estado=ObligacionCiudadano.Estados.CANCELADO).values(
        "concepto_id"
    ).annotate(total=Sum("monto_asignado"))
    objetivos_por_concepto = {fila["concepto_id"]: fila["total"] for fila in objetivos}
    datos_grafica_conceptos = []
    for fila in conceptos_resumen:
        fila["tesoreria_url"] = reverse("tesoreria_concepto_detalle", args=[fila["obligacion__concepto_id"]])
        objetivo = objetivos_por_concepto.get(fila["obligacion__concepto_id"])
        restante = max(objetivo - fila["total_recibido"], Decimal("0.00")) if objetivo is not None else None
        datos_grafica_conceptos.append({
            "nombre": fila["obligacion__concepto__concepto"],
            "aportado": float(fila["total_recibido"]),
            "objetivo": float(objetivo) if objetivo is not None else None,
            "restante": float(restante) if restante is not None else None,
            "porcentaje": float((fila["total_recibido"] / objetivo * 100) if objetivo else 0),
            "superado": bool(objetivo is not None and fila["total_recibido"] > objetivo),
        })
    conceptos_page = _pagina_aportaciones(request, conceptos_resumen, "conceptos_page", 10)
    compatibles = {k: v for k, v in filtros.items() if k in {"naturaleza", "alcance", "manzana", "comite", "mes", "anio"} and v not in ("todos", "todas", "")}
    if fila_general: fila_general["tesoreria_url"] = f"{reverse('tesoreria_operativa')}?{urlencode({**compatibles, 'alcance': 'GENERAL'})}"
    for fila in por_manzana:
        fila["tesoreria_url"] = f"{reverse('tesoreria_operativa')}?{urlencode({**compatibles, 'alcance': 'MANZANA', 'manzana': fila['manzana_id']})}"
    datos_grafica_manzanas = []
    if fila_general:
        datos_grafica_manzanas.append({"nombre": fila_general["nombre"], "total": float(fila_general["total_recibido"])})
    datos_grafica_manzanas.extend(
        {"nombre": fila["nombre"], "total": float(fila["total_recibido"])} for fila in por_manzana
    )
    datos_grafica_ciudadanos = [{
        "nombre": " ".join(filter(None, (
            fila["obligacion__ciudadano__nombre"], fila["obligacion__ciudadano__apellido_paterno"],
            fila["obligacion__ciudadano__apellido_materno"],
        ))),
        "total": float(fila["total_abonado"]),
    } for fila in mayores]
    return render(request, "dashboard/resumen_aportaciones.html", {
        "metricas": metricas,
        "conceptos_resumen": conceptos_resumen,
        # Alias conservado para integraciones que consumían el contexto anterior.
        "conceptos_page": conceptos_page,
        "cantidad_conceptos": len(conceptos_resumen),
        "manzanas_resumen": por_manzana, "movimientos_recientes": movimientos,
        "fila_general": fila_general,
        "manzanas_mostradas": len(por_manzana),
        "manzanas_sin_movimientos": sum(not fila["cantidad_abonos"] for fila in por_manzana),
        "total_territorial_recibido": sum((fila["total_recibido"] for fila in por_manzana), Decimal("0.00")),
        "movimientos_page": movimientos_page,
        "ciudadanos_page": ciudadanos_page,
        "mayores_aportaciones": mayores, "filtros": filtros, "meses": MESES,
        "anios": limitar_finanzas(Abono.objects.all(), request.user, "obligacion__concepto__comite_id").dates("fecha", "year", order="DESC"), "comites": comites_financieros(request.user),
        "manzanas": Manzana.objects.order_by("nombre"), "hay_abonos": limitar_finanzas(Abono.objects.all(), request.user, "obligacion__concepto__comite_id").exists(),
        "hay_filtros": any(v not in ("", "todos", "todas") for v in filtros.values()),
        "export_querystring": export_params.urlencode(),
        "buscar_querystring": urlencode(buscar_params),
        "limite_ciudadanos_actual": ciudadanos_por_pagina,
        "ciudadanos_por_pagina": ciudadanos_por_pagina,
        "opciones_limite_ciudadanos": opciones_limite_ciudadanos,
        "orden_ciudadanos_actual": orden_ciudadanos,
        "opciones_orden_ciudadanos": opciones_orden_ciudadanos,
        "orden_ciudadanos_etiqueta": dict(opciones_orden_ciudadanos)[orden_ciudadanos],
        "limite_movimientos_actual": movimientos_por_pagina,
        "movimientos_por_pagina": movimientos_por_pagina,
        "opciones_limite_movimientos": opciones_limite_movimientos,
        "orden_manzanas_actual": orden_manzanas,
        "opciones_orden_manzanas": opciones_orden_manzanas,
        "incluir_manzanas_inactivas": incluir_inactivas,
        "monto_ciudadanos_visible": monto_ciudadanos_visible,
        "aportaciones_ciudadanos_visibles": aportaciones_ciudadanos_visibles,
        "monto_movimientos_visible": monto_movimientos_visible,
        "ultimo_movimiento_id": ultimo_movimiento_id,
        "resumen_actual": controles["resumen"],
        "concepto_indice_actual": controles["concepto_indice"],
        "campos_control_ciudadanos": _campos_contexto_aportaciones(
            filtros, controles, excluir=("ciudadanos_por_pagina", "orden_ciudadanos", "ciudadanos_pagina"),
        ),
        "campos_control_movimientos": _campos_contexto_aportaciones(
            filtros, controles, excluir=("movimientos_por_pagina", "movimientos_pagina"),
        ),
        "campos_control_manzanas": _campos_contexto_aportaciones(
            filtros, controles, excluir=("orden_manzanas", "incluir_manzanas_inactivas"),
        ),
        "etiquetas_contexto": etiquetas_contexto,
        "return_to": return_to,
        "datos_grafica": {
            "conceptos": datos_grafica_conceptos,
            "manzanas": datos_grafica_manzanas,
            "ciudadanos": datos_grafica_ciudadanos,
        },
    })


@login_required
@acceso_financiero_requerido
def exportar_aportaciones_csv(request):
    abonos = abonos_filtrados(request.GET, queryset=limitar_finanzas(Abono.objects.all(), request.user, "obligacion__concepto__comite_id")).con_estado_reversion().select_related(
        "obligacion__ciudadano", "obligacion__ciudadano__manzana", "obligacion__concepto",
        "obligacion__concepto__manzana", "obligacion__concepto__comite", "creado_por",
    ).order_by("-fecha", "-created_at", "-pk")
    partes = ["aportaciones"]
    naturaleza = request.GET.get("naturaleza")
    if naturaleza in dict(ConceptoTesoreria.Naturalezas.choices):
        partes.append(dict(ConceptoTesoreria.Naturalezas.choices)[naturaleza])
    if request.GET.get("manzana", "").isdigit():
        manzana = Manzana.objects.filter(pk=request.GET["manzana"]).first()
        if manzana:
            partes.append(str(manzana))
    nombre = slugify("_".join(partes))[:90] or "aportaciones"
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{nombre}_{timezone.localdate().isoformat()}.csv"'
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow(["ID de abono", "Fecha", "Ciudadano", "Nombre", "Apellido paterno", "Apellido materno", "No. de contrato", "Manzana actual", "Naturaleza", "Concepto", "Comité", "Alcance", "Manzana del concepto", "Monto abonado", "Estado de la obligación", "Registrado por", "Fecha de registro", "Referencia del comprobante", "Estado del recibo"])
    for abono in abonos.iterator(chunk_size=1000):
        obligacion, concepto, ciudadano = abono.obligacion, abono.obligacion.concepto, abono.obligacion.ciudadano
        writer.writerow([
            abono.pk, abono.fecha.isoformat(), ciudadano.nombre_completo, ciudadano.nombre,
            ciudadano.apellido_paterno, ciudadano.apellido_materno or "Sin información",
            ciudadano.numero_contrato or "Sin asignar", str(ciudadano.manzana) if ciudadano.manzana_id else "Sin asignar",
            concepto.get_naturaleza_display(), concepto.concepto, concepto.comite.nombre,
            concepto.get_alcance_display(), str(concepto.manzana) if concepto.manzana_id else "Sin asignar",
            abono.monto, obligacion.get_estado_display(),
            abono.creado_por.get_username() if abono.creado_por else "Autor no registrado",
            abono.created_at.isoformat(), abono.referencia, "Revertido" if abono.revertido else "Vigente",
        ])
    return response


@login_required
@acceso_financiero_requerido
@transaction.atomic
def crear_concepto_tesoreria(request, pk=None):
    concepto = get_object_or_404(limitar_finanzas(ConceptoTesoreria.objects.all(), request.user, escritura=True), pk=pk) if pk else None
    if not _can_modify_tesoreria(request.user):
        raise Http404
    form = ConceptoTesoreriaForm(request.POST or None, instance=concepto, usuario=request.user)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        if concepto is None:
            obj.creado_por = request.user
        obj.save()
        if concepto is None or form.has_changed():
            registrar_movimiento(request.user, obj,
                RegistroFinanciero.Acciones.CREAR if concepto is None else RegistroFinanciero.Acciones.EDITAR,
                detalle={"campos": form.changed_data})
        messages.success(request, "Se guardó correctamente el concepto de tesorería.")
        return redirect("tesoreria_concepto_detalle", obj.pk)
    can_delete = bool(concepto and _can_delete_tesoreria(request.user, concepto))
    delete_url = reverse("eliminar_concepto_tesoreria", args=[concepto.pk]) if can_delete else ""
    return render(request, "dashboard/tesoreria_form.html", {"form": form, "concepto": concepto, "cancel_url": reverse("tesoreria_operativa"), "can_delete": can_delete, "delete_url": delete_url})


@login_required
@acceso_financiero_requerido
def eliminar_concepto_tesoreria(request, pk):
    concepto = get_object_or_404(limitar_finanzas(ConceptoTesoreria.objects.all(), request.user, escritura=True).select_related("comite", "manzana", "creado_por"), pk=pk)
    if not _can_delete_tesoreria(request.user, concepto):
        messages.error(request, "No tienes permisos para eliminar conceptos de tesorería.")
        return redirect("tesoreria_operativa")
    obligaciones = ObligacionCiudadano.objects.filter(concepto=concepto)
    cantidad_obligaciones = obligaciones.count()
    obligaciones_pendientes = obligaciones.filter(estado=ObligacionCiudadano.Estados.PENDIENTE).count()
    obligaciones_pagadas = obligaciones.filter(estado=ObligacionCiudadano.Estados.PAGADO).count()
    abonos = Abono.objects.filter(obligacion__concepto=concepto)
    cantidad_abonos = abonos.count()
    total_abonado = abonos.aggregate(total=Sum("monto"))["total"] or Decimal("0.00")
    if request.method == "POST":
        try:
            with transaction.atomic():
                registrar_movimiento(request.user, concepto, RegistroFinanciero.Acciones.ELIMINAR,
                    detalle={"obligaciones": cantidad_obligaciones, "abonos": cantidad_abonos, "total_abonado": str(total_abonado)})
                concepto.delete()
        except ProtectedError:
            messages.error(request, "No se pudo eliminar porque existen registros protegidos relacionados.")
            return redirect("tesoreria_concepto_detalle", pk)
        messages.success(request, "El concepto de tesorería fue eliminado correctamente.")
        return redirect("tesoreria_operativa")
    return render(request, "dashboard/confirmar_eliminacion.html", {"object_type": "concepto de tesorería", "object_label": concepto.concepto, "warning_message": "Esta acción eliminará permanentemente el concepto, todas sus obligaciones ciudadanas y todos los abonos asociados. El historial eliminado no podrá recuperarse.", "cancel_url": reverse("tesoreria_concepto_detalle", args=[concepto.pk]), "deletion_summary": [{"label": "Concepto", "value": concepto.concepto}, {"label": "Naturaleza", "value": concepto.get_naturaleza_display()}, {"label": "Fecha", "value": concepto.fecha}, {"label": "Comité", "value": concepto.comite.nombre}, {"label": "Cantidad de obligaciones", "value": cantidad_obligaciones}, {"label": "Obligaciones pendientes", "value": obligaciones_pendientes}, {"label": "Obligaciones pagadas", "value": obligaciones_pagadas}, {"label": "Cantidad de abonos", "value": cantidad_abonos}, {"label": "Total abonado histórico", "value": _money(total_abonado)}]})


@login_required
@require_POST
@acceso_financiero_requerido
def generar_obligaciones_tesoreria(request, pk):
    if not _can_modify_tesoreria(request.user):
        raise Http404
    concepto = get_object_or_404(limitar_finanzas(ConceptoTesoreria.objects.all(), request.user, escritura=True).select_related("manzana"), pk=pk)
    try:
        resultado = generar_obligaciones_faltantes(concepto, usuario=request.user)
    except ValidationError as error:
        detalle = "; ".join(error.messages)
        messages.error(request, f"No se generaron obligaciones: {detalle}")
        return redirect("tesoreria_operativa")

    if resultado.total_objetivo == 0:
        messages.warning(request, "No existen ciudadanos activos para el alcance seleccionado.")
    elif resultado.creados == 0:
        messages.info(request, "Todas las obligaciones del alcance seleccionado ya estaban generadas.")
    elif resultado.existentes:
        messages.success(
            request,
            f"Se crearon {resultado.creados} obligaciones. {resultado.existentes} ya existían.",
        )
    else:
        territorio = (
            str(concepto.manzana)
            if concepto.alcance == concepto.Alcances.MANZANA
            else "toda la comunidad"
        )
        messages.success(request, f"Se crearon {resultado.creados} obligaciones para {territorio}.")
    return redirect("tesoreria_operativa")


def _filtros_obligaciones(params):
    return {campo: params.get(campo, defecto) for campo, defecto in (
        ("q", ""), ("estado", "todos"), ("manzana", "todas"), ("sexo", "todos"),
        ("rango_edad", "todas"), ("motivo_alta", "todos"), ("saldo", "todos"),
    )}


def _metricas_concepto(concepto, usuario=None):
    obligaciones = ObligacionCiudadano.objects.filter(concepto=concepto)
    if usuario is not None:
        obligaciones = limitar_finanzas(obligaciones, usuario, "concepto__comite_id")
    resumen = obligaciones.aggregate(
        total=Count("pk"), pagadas=Count("pk", filter=Q(estado=ObligacionCiudadano.Estados.PAGADO)),
        pendientes=Count("pk", filter=Q(estado=ObligacionCiudadano.Estados.PENDIENTE)),
        canceladas=Count("pk", filter=Q(estado=ObligacionCiudadano.Estados.CANCELADO)),
        total_asignado=Sum("monto_asignado", filter=~Q(estado=ObligacionCiudadano.Estados.CANCELADO)),
    )
    resumen["total_asignado"] = resumen["total_asignado"] or Decimal("0.00")
    # Alias conservado para integraciones internas anteriores; la interfaz usa "asignado".
    resumen["total_generado"] = resumen["total_asignado"]
    resumen["total_abonado"] = Abono.objects.vigentes().filter(
        obligacion_id__in=Subquery(obligaciones.values("pk")),
        obligacion__estado__in=[ObligacionCiudadano.Estados.PENDIENTE, ObligacionCiudadano.Estados.PAGADO],
    ).aggregate(total=Sum("monto"))["total"] or Decimal("0.00")
    resumen["saldo_pendiente"] = max(resumen["total_asignado"] - resumen["total_abonado"], Decimal("0.00"))
    aplicables = resumen["pagadas"] + resumen["pendientes"]
    resumen["porcentaje_cumplimiento"] = round(resumen["pagadas"] / aplicables * 100, 1) if aplicables else 0
    resumen["estado_general"] = "SIN_GENERAR" if not resumen["total"] else ("CON_PENDIENTES" if resumen["pendientes"] else "COMPLETADO")
    resumen["estado_general_label"] = _etiqueta_estado_general(resumen["estado_general"])
    return resumen


@login_required
@acceso_financiero_requerido
def tesoreria_concepto_detalle(request, pk):
    concepto = get_object_or_404(limitar_finanzas(ConceptoTesoreria.objects.all(), request.user).select_related("comite", "manzana", "creado_por"), pk=pk)
    metricas = _metricas_concepto(concepto, request.user)
    concepto.cantidad_obligaciones = metricas["total"]
    concepto.cantidad_pagada = metricas["pagadas"]
    concepto.cantidad_pendiente = metricas["pendientes"]
    concepto.cantidad_cancelada = metricas["canceladas"]
    obligaciones = anotar_obligaciones(limitar_finanzas(ObligacionCiudadano.objects.filter(concepto=concepto), request.user, "concepto__comite_id"))
    obligaciones = aplicar_filtros_obligaciones(obligaciones, request.GET).prefetch_related(
        Prefetch("abonos", queryset=Abono.objects.con_estado_reversion().select_related("creado_por").order_by("-fecha", "-created_at"))
    )
    page = Paginator(obligaciones, 25).get_page(request.GET.get("page"))
    page.previous_querystring = _page_querystring(request, "page", page.previous_page_number()) if page.has_previous() else ""
    page.next_querystring = _page_querystring(request, "page", page.next_page_number()) if page.has_next() else ""
    export_params = request.GET.copy()
    export_params.pop("page", None)
    export_params.pop("return_to", None)
    filtros = _filtros_obligaciones(request.GET)
    listado = reverse("tesoreria_operativa")
    retorno = request.GET.get("return_to", "")
    if not (url_has_allowed_host_and_scheme(retorno, allowed_hosts=set())
            and urlsplit(retorno).path == listado):
        retorno = listado
    filtros_base = _filtros_obligaciones({})
    can_abonar = (
        puede_operar_finanzas(request.user)
        and limitar_cobros(ObligacionCiudadano.objects.filter(concepto=concepto), request.user).exists()
    )
    return render(request, "dashboard/tesoreria_detalle.html", {
        "concepto": concepto, "obligaciones": page.object_list, "page_obj": page, "filtros": filtros,
        "retorno_tesoreria": retorno,
        "detalle_sin_filtros": request.path + ("?" + urlencode({"return_to": retorno}) if retorno != listado else ""),
        "hay_filtros": filtros != filtros_base,
        "filtros_avanzados": any(filtros[campo] != filtros_base[campo]
                                 for campo in ("manzana", "sexo", "rango_edad", "motivo_alta", "saldo")),
        "metricas": metricas, "manzanas": Manzana.objects.order_by("nombre"), "sexos": Ciudadano.Sexos.choices,
        "motivos_alta": Ciudadano.MotivosAlta.choices, "can_modify": _can_modify_tesoreria(request.user, concepto),
        "can_abonar": can_abonar,
        "export_querystring": export_params.urlencode(), "current_querystring": export_params.urlencode(),
    })


@login_required
@acceso_financiero_requerido
def exportar_obligaciones_tesoreria_csv(request, pk):
    concepto = get_object_or_404(limitar_finanzas(ConceptoTesoreria.objects.all(), request.user).select_related("manzana"), pk=pk)
    obligaciones = aplicar_filtros_obligaciones(
        anotar_obligaciones(limitar_finanzas(ObligacionCiudadano.objects.filter(concepto=concepto), request.user, "concepto__comite_id")), request.GET
    )
    partes = ["obligaciones", concepto.get_naturaleza_display(), concepto.concepto]
    if concepto.manzana_id: partes.append(str(concepto.manzana))
    nombre = slugify("_".join(partes))[:100] or f"obligaciones-{concepto.pk}"
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{nombre}_{timezone.localdate().isoformat()}.csv"'
    response.write("\ufeff"); writer = csv.writer(response)
    writer.writerow(["Ciudadano", "Nombre", "Apellido paterno", "Apellido materno", "No. de contrato", "Manzana actual", "Sexo", "Fecha de nacimiento", "Edad actual", "Motivo de alta", "Monto asignado", "Total abonado", "Saldo pendiente", "Estado", "Último abono", "Registrado por", "Fecha de registro", "Toma del cobro", "Contrato al generar", "Periodo mensual de agua"])
    for o in obligaciones.iterator():
        c = o.ciudadano
        writer.writerow([c.nombre_completo, c.nombre, c.apellido_paterno, c.apellido_materno or "Sin información",
            c.numero_contrato or "Sin información", str(c.manzana) if c.manzana_id else "Sin asignar",
            c.get_sexo_display() or "No especificado", c.fecha_nacimiento.isoformat() if c.fecha_nacimiento else "Sin información",
            c.edad_actual if c.edad_actual is not None else "Sin información", c.get_motivo_alta_display() or "Sin información",
            o.monto_asignado, o.total_abonado_calc, o.saldo_pendiente_calc, o.get_estado_display(),
            o.ultimo_abono.isoformat() if o.ultimo_abono else "Sin información",
            o.creado_por.get_username() if o.creado_por else "Autor no registrado", o.created_at.isoformat(),
            o.numero_toma_registrado, o.numero_contrato_registrado, concepto.periodo_agua.isoformat() if concepto.periodo_agua else ""])
    return response


@login_required
@acceso_financiero_requerido
def acreditar_obligacion(request, pk):
    obligacion = get_object_or_404(limitar_cobros(ObligacionCiudadano.objects.all(), request.user).select_related("ciudadano", "concepto"), pk=pk)
    if not puede_operar_finanzas(request.user):
        raise Http404
    reversion_id = request.POST.get("reversion") if request.method == "POST" else request.GET.get("reversion")
    correccion = None
    if reversion_id:
        from apps.tesoreria.models import ReversionAbono
        from apps.tesoreria.selectores import identificador_valido
        from apps.tesoreria.reversiones import puede_solicitar
        correccion = get_object_or_404(
            ReversionAbono.objects.select_related("abono__obligacion__concepto"),
            pk=identificador_valido(reversion_id), estado="APROBADA", abono__obligacion=obligacion,
        )
        if not puede_solicitar(request.user, correccion.abono):
            raise Http404
        if correccion.reemplazo_id and request.method == "GET":
            return redirect("recibo_abono", correccion.reemplazo.folio_recibo)
    concepto_url = reverse("tesoreria_concepto_detalle", args=[obligacion.concepto_id])
    selector_url = reverse("seleccionar_obligacion")
    siguiente = request.POST.get("next", request.GET.get("next", ""))
    if not (
        url_has_allowed_host_and_scheme(siguiente, allowed_hosts=set())
        and urlsplit(siguiente).path in (concepto_url, selector_url)
    ):
        siguiente = concepto_url
    if request.method == "POST":
        form = AbonoForm(request.POST, obligacion=obligacion, usuario=request.user)
        if form.is_valid():
            try:
                abono = obligacion.acreditar(form.cleaned_data["monto"], form.cleaned_data["fecha"], form.cleaned_data["notas"], usuario=request.user, referencia=form.cleaned_data["referencia"], fondo=form.cleaned_data.get("fondo_recurso"), medio=form.cleaned_data.get("medio_recurso"), clave_operacion=form.cleaned_data.get("clave_recurso"), reversion=correccion)
                saldo = obligacion.saldo_pendiente
                messages.success(request, format_html(
                    'Abono registrado. Saldo pendiente: ${}. <a href="{}" target="_blank" rel="noopener">Imprimir recibo {}</a>',
                    f"{saldo:.2f}", reverse("recibo_abono", args=[abono.folio_recibo]), abono.folio_recibo,
                ))
                return redirect(siguiente)
            except Exception as exc:
                form.add_error(None, exc)
    else:
        form = AbonoForm(obligacion=obligacion, usuario=request.user)
    abonos = list(obligacion.abonos.con_estado_reversion().select_related("creado_por").order_by("-fecha", "-created_at", "-pk"))
    return render(request, "dashboard/tesoreria_abono_form.html", {
        "form": form, "obligacion": obligacion,
        "abonos": abonos,
        "correccion": correccion,
        "hay_importes_desconocidos": any(abono.monto is None for abono in abonos),
        "next": siguiente,
    })


@login_required
@acceso_financiero_requerido
def actividad_financiera(request):
    registros = limitar_finanzas(RegistroFinanciero.objects.select_related("usuario", "comite"), request.user)
    comite = request.GET.get("comite", "")
    if comite.isdigit():
        registros = registros.filter(comite_id=int(comite))
    concepto = request.GET.get("concepto", "")
    if concepto.isdigit():
        registros = registros.filter(concepto_id_registrado=int(concepto))
    from django_tables2 import RequestConfig
    from apps.tesoreria.tablas import ActividadFinancieraTable
    tabla = ActividadFinancieraTable(registros)
    RequestConfig(request, paginate={"per_page": 50}).configure(tabla)
    pagina = tabla.page
    pagina.previous_querystring = _page_querystring(request, "pagina", pagina.previous_page_number()) if pagina.has_previous() else ""
    pagina.next_querystring = _page_querystring(request, "pagina", pagina.next_page_number()) if pagina.has_next() else ""
    return render(request, "dashboard/actividad_financiera.html", {
        "pagina": pagina, "tabla_actividad": tabla, "comites": comites_financieros(request.user), "comite_actual": comite,
    })


@login_required
@acceso_agua_requerido
def crear_cuota_mensual_agua(request):
    form = CuotaMensualAguaForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                comite = comite_agua()
                periodo = form.cleaned_data["periodo"]
                concepto = ConceptoTesoreria.objects.create(
                    creado_por=request.user, origen="AGUA", naturaleza="PAGO", alcance="GENERAL",
                    comite=comite, periodo_agua=periodo, anio_periodo=periodo.year, fecha=periodo,
                    concepto=f"Agua · {periodo:%m/%Y}", descripcion=form.cleaned_data["descripcion"],
                    monto_individual=form.cleaned_data["monto"],
                )
                registrar_movimiento(request.user, concepto, RegistroFinanciero.Acciones.CREAR)
                resultado = generar_obligaciones_faltantes(concepto, usuario=request.user)
        except ValidationError as error:
            form.add_error(None, "; ".join(error.messages))
        except IntegrityError:
            form.add_error(None, "Ya existe una cuota de agua para ese mes. Revisa Tesorería antes de crear otra.")
        else:
            messages.success(request, f"Cuota mensual creada con {resultado.creados} obligaciones para tomas activas.")
            return redirect("tesoreria_concepto_detalle", concepto.pk)
    return render(request, "dashboard/cuota_mensual_agua.html", {"form": form})


@login_required
@acceso_financiero_requerido
def seleccionar_obligacion(request):
    if es_delegado_operativo(request.user) or not puede_operar_finanzas(request.user):
        raise Http404
    from apps.tesoreria.forms import SeleccionarObligacionForm
    from apps.tesoreria.selectores import obligaciones_pendientes
    form = SeleccionarObligacionForm(request.POST if request.method == "POST" else None, usuario=request.user)
    if request.method == "POST" and form.is_valid():
        destino = reverse("acreditar_obligacion", args=[form.cleaned_data["obligacion"].pk])
        if request.POST.get("desde_selector"):
            destino += "?" + urlencode({"next": reverse("seleccionar_obligacion")})
        return redirect(destino)
    buscar = request.GET.get("buscar", "").strip()
    opciones = obligaciones_pendientes(request.user).filter(filtro_busqueda_ciudadano(buscar, prefijo="ciudadano__", extra_fields=("ciudadano__toma__numero_toma",)))[:20] if len(buscar) >= 2 else []
    return render(request, "dashboard/seleccionar_obligacion.html", {"form": form, "buscar": buscar, "opciones": opciones})


@login_required
@acceso_financiero_requerido
def recibo_abono(request, folio=None):
    folio = (folio or request.GET.get("folio", "")).strip().upper()
    if not folio:
        return render(request, "dashboard/buscar_recibo.html")
    coincidencia = re.fullmatch(r"PD-A-([0-9]{8,19})", folio)
    if not coincidencia or not 0 < int(coincidencia[1]) <= 2**63 - 1:
        return render(request, "dashboard/buscar_recibo.html", {"folio": folio, "error": "No se encontró el recibo."}, status=404)
    abonos = limitar_finanzas(Abono.objects.all(), request.user, "obligacion__concepto__comite_id")
    abono = get_object_or_404(abonos.select_related("obligacion__ciudadano__manzana", "obligacion__concepto__comite", "creado_por", "movimiento_recurso__fondo"), pk=int(coincidencia[1]))
    origen = request.GET.get("return_to", "")
    expediente_url = reverse("perfil_ciudadano", args=[abono.obligacion.ciudadano_id])
    if not (
        url_has_allowed_host_and_scheme(origen, allowed_hosts=set())
        and urlsplit(origen).path == expediente_url
        and Ciudadano.objects.visibles_para(request.user).filter(pk=abono.obligacion.ciudadano_id).exists()
    ):
        origen = ""
    from apps.tesoreria.reversiones_views import contexto_recibo
    return render(request, "dashboard/recibo_abono.html", {
        "abono": abono, "obligacion": abono.obligacion, "expediente_origen": origen,
        "reemplazo_de": getattr(abono, "corrige_reversion", None),
        **contexto_recibo(request.user, abono),
    })
