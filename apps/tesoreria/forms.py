from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.core.forms import DashboardFormMixin
from apps.operacion.alcance import manzanas_disponibles_para_instancia
from .models import Abono, ConceptoTesoreria, ObligacionCiudadano


class BuscarAportacionesForm(DashboardFormMixin, forms.Form):
    """Valida la URL compartible de la búsqueda de movimientos."""

    q = forms.CharField(required=False, label="Buscar ciudadano, contrato, concepto o referencia")
    mes = forms.ChoiceField(required=False, choices=[("todos", "Todos")], label="Mes")
    anio = forms.ChoiceField(required=False, choices=[("todos", "Todos")], label="Año")
    naturaleza = forms.ChoiceField(
        required=False, label="Naturaleza",
        choices=[("todos", "Todas"), *ConceptoTesoreria.Naturalezas.choices],
    )
    alcance = forms.ChoiceField(
        required=False, label="Alcance",
        choices=[("todos", "Todos"), *ConceptoTesoreria.Alcances.choices],
    )
    manzana = forms.ChoiceField(required=False, choices=[("todas", "Todas las manzanas")], label="Manzana")
    comite = forms.ChoiceField(required=False, choices=[("todos", "Todos los comités")], label="Comité")
    concepto = forms.CharField(required=False, label="Concepto")
    estado = forms.ChoiceField(
        required=False, label="Estado de la obligación",
        choices=[("todos", "Todos"), *ObligacionCiudadano.Estados.choices],
    )
    fecha_inicial = forms.DateField(required=False, label="Fecha inicial", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    fecha_final = forms.DateField(required=False, label="Fecha final", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    importe_minimo = forms.DecimalField(required=False, min_value=0, label="Importe mínimo")
    importe_maximo = forms.DecimalField(required=False, min_value=0, label="Importe máximo")
    orden = forms.ChoiceField(required=False, choices=[
        ("reciente", "Más reciente"), ("antiguo", "Más antiguo"),
        ("mayor_importe", "Mayor importe"), ("menor_importe", "Menor importe"),
        ("ciudadano", "Ciudadano"), ("concepto", "Concepto"),
    ])
    por_pagina = forms.ChoiceField(required=False, choices=[("10", "10"), ("25", "25"), ("50", "50")])

    def __init__(self, *args, anios=(), manzanas=(), comites=(), meses=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["mes"].choices += [(str(v), n) for v, n in meses]
        self.fields["anio"].choices += [(str(a), str(a)) for a in anios]
        self.fields["manzana"].choices += [(str(m.pk), str(m)) for m in manzanas]
        self.fields["comite"].choices += [(str(c.pk), c.nombre) for c in comites]
        self.fields["q"].widget.attrs.update({"placeholder": "Nombre, contrato, concepto o referencia", "autocomplete": "off"})
        self.fields["concepto"].widget.attrs["placeholder"] = "Nombre o descripción"
        self._apply_dashboard_widgets()

    def clean(self):
        data = super().clean()
        if data.get("fecha_inicial") and data.get("fecha_final") and data["fecha_inicial"] > data["fecha_final"]:
            self.add_error("fecha_final", "La fecha final debe ser posterior a la fecha inicial.")
        if data.get("importe_minimo") is not None and data.get("importe_maximo") is not None and data["importe_minimo"] > data["importe_maximo"]:
            self.add_error("importe_maximo", "El importe máximo debe ser mayor o igual al mínimo.")
        return data


class ConceptoTesoreriaForm(DashboardFormMixin, forms.ModelForm):
    class Meta:
        model = ConceptoTesoreria
        fields = ["naturaleza", "alcance", "manzana", "comite", "concepto", "descripcion", "monto_individual", "fecha", "anio_periodo"]
        widgets = {"fecha": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}), "descripcion": forms.Textarea(attrs={"rows": 4})}
        labels = {
            "naturaleza": "Pago o Cooperación",
            "alcance": "Alcance",
            "manzana": "Manzana",
            "comite": "Comité",
            "concepto": "Concepto",
            "descripcion": "Descripción",
            "monto_individual": "Monto individual",
            "fecha": "Fecha",
            "anio_periodo": "Año del periodo (opcional)",
        }

    def __init__(self, *args, usuario=None, **kwargs):
        super().__init__(*args, **kwargs)
        if usuario is not None:
            from .autorizacion import comites_financieros
            self.fields["comite"].queryset = comites_financieros(usuario, escritura=True)
        self.fields["manzana"].queryset = manzanas_disponibles_para_instancia(self.instance)
        self.fields["manzana"].empty_label = "Selecciona una manzana"
        self._apply_dashboard_widgets()


class AbonoForm(DashboardFormMixin, forms.ModelForm):
    fondo_recurso = forms.ModelChoiceField(queryset=None, required=False, label="Fondo que recibe el cobro (opcional)", help_text="Solo selecciona un fondo si este dinero no estaba incluido en su apertura. Los cobros sin fondo siguen formando parte de la recaudación.")
    medio_recurso = forms.ChoiceField(required=False, choices=[("", "Sin atribuir a un fondo"), ("EFECTIVO", "Efectivo"), ("TRANSFERENCIA", "Transferencia")], label="Medio de pago")
    clave_recurso = forms.UUIDField(widget=forms.HiddenInput, error_messages={"required": "Vuelve a abrir el formulario para registrar este pago."})

    class Meta:
        model = Abono
        fields = ["monto", "fecha", "referencia", "notas"]
        widgets = {"fecha": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}), "notas": forms.Textarea(attrs={"rows": 3})}
        labels = {"monto": "Monto a abonar", "fecha": "Fecha", "notas": "Notas"}

    def __init__(self, *args, obligacion=None, usuario=None, **kwargs):
        self.obligacion = obligacion
        self.usuario = usuario
        super().__init__(*args, **kwargs)
        from .balance_autorizacion import fondos_visibles, puede_gestionar_fondo, requiere_fondo_delegacion
        from .models import FondoRecurso
        import uuid
        self.fields["fondo_recurso"].queryset = FondoRecurso.objects.none()
        if usuario is not None and obligacion is not None:
            ids = [f.pk for f in fondos_visibles(usuario).filter(activo=True, comite_id=obligacion.concepto.comite_id) if puede_gestionar_fondo(usuario, f) and (not f.manzana_id or (obligacion.concepto.alcance == "MANZANA" and obligacion.concepto.manzana_id == f.manzana_id))]
            campo_fondo = self.fields["fondo_recurso"]
            campo_fondo.queryset = FondoRecurso.objects.filter(pk__in=ids)
            if requiere_fondo_delegacion(usuario, obligacion):
                campo_fondo.label = "Fondo de Delegación"
                campo_fondo.required = True
                self.fields["medio_recurso"].required = True
                campo_fondo.help_text = "Selecciona el apartado que recibe el pago."
                if len(ids) == 1:
                    campo_fondo.initial = ids[0]
                if not ids:
                    campo_fondo.help_text = "Abre un fondo de Delegación antes de registrar el pago."
                self.fields["medio_recurso"].choices = [("", "Selecciona el medio"), ("EFECTIVO", "Efectivo"), ("TRANSFERENCIA", "Transferencia")]
        self.fields["clave_recurso"].initial = uuid.uuid4
        self._apply_dashboard_widgets()
        if not self.is_bound:
            self.fields["fecha"].initial = timezone.localdate()
            if obligacion:
                self.fields["monto"].initial = obligacion.saldo_pendiente

    def clean(self):
        data = super().clean()
        if not self.errors and bool(data.get("fondo_recurso")) != bool(data.get("medio_recurso")):
            raise ValidationError("Selecciona conjuntamente el fondo y su medio, o deja ambos vacíos.")
        if data.get("medio_recurso") == "TRANSFERENCIA" and not data.get("referencia"):
            self.add_error("referencia", "Indica la referencia de la transferencia recibida.")
        return data

    def clean_monto(self):
        monto = self.cleaned_data["monto"]
        if monto <= 0:
            raise ValidationError("El monto del abono debe ser mayor que cero.")
        reintento = False
        if self.usuario is not None and self.data.get("clave_recurso"):
            import uuid
            try:
                clave = uuid.UUID(str(self.data["clave_recurso"]))
                anterior = Abono.de_operacion(clave)
                reintento = anterior is not None and (
                    anterior.creado_por_id, anterior.obligacion_id, anterior.monto
                ) == (self.usuario.pk, self.obligacion.pk, monto)
            except (ValueError, TypeError, AttributeError):
                pass
        if self.obligacion and monto > self.obligacion.saldo_pendiente and not reintento:
            raise ValidationError(f"El abono no puede superar el saldo pendiente de ${self.obligacion.saldo_pendiente:.2f}.")
        return monto


class SeleccionarObligacionForm(DashboardFormMixin, forms.Form):
    from dal import autocomplete
    ciudadano = forms.ModelChoiceField(queryset=None, label="Ciudadano", widget=autocomplete.ModelSelect2(url="ciudadano_financiero_autocomplete", attrs={"data-placeholder": "Busca por nombre, contrato o toma", "data-minimum-input-length": 2, "data-width": "100%"}))
    obligacion = forms.ModelChoiceField(queryset=None, label="Obligación pendiente", widget=autocomplete.ModelSelect2(url="obligacion_financiera_autocomplete", forward=["ciudadano"], attrs={"data-placeholder": "Selecciona primero el ciudadano", "data-width": "100%"}))

    def __init__(self, *args, usuario, **kwargs):
        from .selectores import ciudadanos_con_obligaciones, obligaciones_pendientes, identificador_valido
        super().__init__(*args, **kwargs)
        self.fields["ciudadano"].queryset = ciudadanos_con_obligaciones(usuario)
        ciudadano = identificador_valido(self.data.get("ciudadano", "")) if self.is_bound else None
        self.fields["obligacion"].queryset = obligaciones_pendientes(usuario).filter(ciudadano_id=ciudadano) if ciudadano is not None else ObligacionCiudadano.objects.none()
        # Preserve remote widgets and their dependent-field forwarding.
        for field in self.fields.values():
            field.widget.attrs["class"] = "pd-input"
