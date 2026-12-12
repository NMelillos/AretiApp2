"""Scoped analytical label widening without redistributing monetary columns."""
from contextvars import ContextVar

_layout = ContextVar("analytical_layout", default=None)


def active():
    return _layout.get() is not None


def render(st, function, arguments):
    key = arguments.get("selection_key") or "executive_" + arguments["level"]
    scope = "analytical_report_" + key
    state = {"scope": scope, "index": 0, "ready": False}
    with st.container(key=scope):
        token = _layout.set(state)
        try:
            return function(**arguments)
        finally:
            _layout.reset(token)


def column_expressions(widths):
    # Streamlit's equal flex growth distributes the 2px row gaps equally.
    gap_share = 2 * (len(widths) - 1) / len(widths)
    return [f"calc({100 * width / sum(widths):.12f}cqw - {gap_share:.12f}px)" for width in widths]


def columns(st, widths, *, ai=False, full=True):
    state = _layout.get()
    if state is None:
        return st.columns(widths)
    scope = f'.st-key-{state["scope"]}'
    expressions = state.setdefault("expressions", column_expressions(widths))
    if not state["ready"]:
        first = expressions[0]
        original_label = f"calc(0.8 * {first} - 8px)" if ai or full else first
        # Administration: 86.70px text + 12px padding/border + 1.30px tolerance.
        label = f"max(100px, {original_label})"
        state["label"] = label
        state["original_label"] = original_label
        state["ai_track"] = f"calc({first} - {original_label} - 16px)" if ai or full else None
        state["ready"] = True
        income_label = f', {scope} [class*="st-key-executive_income_charity_"]:not([class*="st-key-executive_income_charity_category_"]):not([class*="st-key-executive_income_charity_subcategory_"])' if full else ''
        st.markdown(f"""<style>
        /* Reserve the horizontal scrollbar's clearance, not inter-row spacing. */
        {scope} {{ container-type: inline-size; overflow-x: auto; max-width: {'none' if full else '1120px'}; padding-bottom: 18px; }}
        {scope} [data-testid="stElementContainer"]:has(style) {{ display: none; }}
        {scope} [data-testid="stElementContainer"]:has(.drill-inline-context) {{ display: none; }}
        {scope} [class*="st-key-executive_group_"]{income_label} {{ width: calc(2 * {label}) !important; }}
        {scope} [class*="st-key-executive_category_"],
        {scope} [class*="st-key-executive_income_charity_category_"] {{
            width: calc(1.5 * {label}) !important; position: relative; left: calc(0.5 * {label}); align-self: flex-start !important;
        }}
        {scope} [class*="st-key-executive_subcategory_"],
        {scope} [class*="st-key-executive_income_charity_subcategory_"] {{
            width: {label} !important; position: relative; left: {label}; align-self: flex-start !important;
        }}
        {scope} [class*="st-key-executive_hierarchy_branch_"]::before,
        {scope} [class*="st-key-income_charity_branch_"]::before {{ left: 0; }}
        {scope} [class*="st-key-executive_ai_"] button {{
            min-width: 2.5rem !important; white-space: nowrap !important;
        }}
        {scope} [class*="st-key-executive_ai_"] button p {{
            white-space: nowrap !important; overflow-wrap: normal !important; word-break: normal !important;
        }}
        {scope} [class*="st-key-executive_group_"] button p,
        {scope} [class*="st-key-executive_category_"] button p,
        {scope} [class*="st-key-executive_subcategory_"] button p,
        {scope} [class*="st-key-executive_income_charity_"] button p {{
            overflow-wrap: normal; word-break: normal; hyphens: none; white-space: normal;
        }}
        </style>""", unsafe_allow_html=True)
    label = state["label"]
    original_label = state["original_label"]
    key = f'analytical_row_{state["scope"]}_{state["index"]}'
    state["index"] += 1
    selector = f'.st-key-{key}'
    ai_track = state.get("ai_track")
    ai_clearance = f" + max(0px, calc(2.5rem - {ai_track}))" if ai_track else ""
    nested_ai = f"minmax(2.5rem, {ai_track})" if ai_track else f"calc({expressions[0]} - {original_label} - 16px)"
    template = " ".join([f"calc({expressions[0]} + 2 * {label} - {original_label}{ai_clearance})"] + expressions[1:])
    st.markdown(f"""<style>
    {selector} > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"] {{
        display: grid !important; grid-template-columns: {template};
        width: max-content !important; max-width: none !important; column-gap: 2px !important;
    }}
    {selector} > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {{ width: auto !important; min-width: 0 !important; }}
    {selector} > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"] > [data-testid="stColumn"]:first-child [data-testid="stHorizontalBlock"] {{
        display: grid !important; grid-template-columns: calc(2 * {label}) {nested_ai};
        column-gap: 16px !important;
    }}
    {selector} > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"] > [data-testid="stColumn"]:first-child [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {{
        width: auto !important; min-width: 0 !important;
    }}
    </style>""", unsafe_allow_html=True)
    with st.container(key=key):
        return st.columns(widths)
