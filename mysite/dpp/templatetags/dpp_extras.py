from django import template

register = template.Library()

# Used for rendering a dict recursively
@register.inclusion_tag('dpp/partials/nested_dict.html')
def render_dict(data):
    return {'data': data}

@register.filter
def get_attr(obj, attr):
    """Get attribute from object"""
    return getattr(obj, attr, '')

@register.filter
def get_fields(obj):
    """Get all fields from a model instance"""
    fields = []
    if not obj:
        return []
    for field in obj._meta.fields:
        value = get_attr(obj, field.name)
        if field.choices and hasattr(obj, f"get_{field.name}_display"):
            value = getattr(obj, f"get_{field.name}_display")()  # label instead of stored code
        fields.append({
            'name': field.name,
            'verbose_name': field.verbose_name,
            'value': value,
            'editable': field.editable,
        })
    return fields

@register.filter
def get_verbose_fields(obj):
    """Get the verbose fields (for printing) from a model instance"""
    fields = []
    for field in obj._meta.fields:
        if field not in ['id']:
            name = field.verbose_name if field.verbose_name else field.name
            fields.append({
                'name': name,
                'value': getattr(obj, field.name, '—')
            })
    return fields

@register.filter
def sentencecase(obj: str):
    if len(obj) == 1:
        return obj.upper()
    else:
        return obj[0].upper() + obj[1:]

@register.filter
def lookup(dictionary, key):
    return dictionary.get(key)


@register.simple_tag(takes_context=True)
def nav_active(context, *prefixes):
    """Return 'active' when the current URL name starts with one of `prefixes`.
    Used to highlight the current section in the sidebar."""
    request = context.get("request")
    match = getattr(request, "resolver_match", None)
    name = match.url_name if match and match.url_name else ""
    return "active" if any(name.startswith(p) for p in prefixes) else ""

@register.filter
def sigfig(value, digits=4):
    """Format a number with `digits` significant figures (scientific notation for very large/small values)."""
    try:
        return f"{float(value):.{int(digits)}g}"
    except (TypeError, ValueError):
        return value
