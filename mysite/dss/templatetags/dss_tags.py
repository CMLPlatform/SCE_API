from django import template

register = template.Library()

@register.filter
def get_field(form, field_name: str):
    """{{ form|get_field:"group_weight_economic" }} → the BoundField."""
    return form[field_name]
 
@register.filter
def get_item(dict, key):
    """Get value from dict: dict[key]."""
    return dict.get(key, [])


@register.filter
def bs_field(field, size: str = "sm"):
    """Render a BoundField's widget with Bootstrap classes (and is-invalid)."""
    from django import forms
    widget = field.field.widget
    suffix = f" form-control-{size}" if size else ""
    if isinstance(widget, forms.CheckboxInput):
        css = "form-check-input"
    elif isinstance(widget, (forms.Select, forms.SelectMultiple)):
        css = "form-select" + (f" form-select-{size}" if size else "")
    else:
        css = "form-control" + suffix
    if field.errors:
        css += " is-invalid"
    return field.as_widget(attrs={"class": css})


@register.filter
def split(value: str, sep: str = " "):
    """'a b c'|split → ['a', 'b', 'c']."""
    return value.split(sep) if sep != " " else value.split()


@register.filter
def pairs(value: str):
    """'a:x,b:y'|pairs → [('a', 'x'), ('b', 'y')]."""
    return [tuple(item.split(":", 1)) for item in value.split(",")]
