import functools
import io
import logging
import os.path
import re
from collections import OrderedDict, defaultdict
from datetime import datetime

from django.conf import settings
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views import View
from django.views.generic import TemplateView
from haystack.generic_views import FacetedSearchMixin as BaseFacetedSearchMixin
from haystack.generic_views import FacetedSearchView as BaseFacetedSearchView
from pyexcel import Sheet

# from webpack_loader import utils as webpack
from dv.lib import utils
from dv.models import (
    ProgrammeArea,
    State,
    StaticContent,
)
from dv.views.facets_rules import (
    BASE_FACETS,
    BILATERAL_INITIATIVE_FACETS,
    COUNTRY_SORT_BOOST,
    FACET_LIMIT,
    FACET_MIN_COUNT,
    NEWS_FACETS,
    ORG_ROLE_SORT,
    ORGANISATION_FACETS,
    PROGRAMME_FACETS,
    PROJECT_FACETS,
    ModelFacetRules,
)

from ..lib.assets import load_manifest
from .dataviz import get_seo_context
from .search_form import EeaAutoFacetedSearchForm, EeaFacetedSearchForm

SCENARIOS = (
    "index",
    "grants",
    "partners",
    "projects",
    "goals",
    "compare",
)

logger = logging.getLogger()


_COMPONENTS_DEFS_FILE = os.path.join(settings.BASE_DIR, "assets/js/root-instances.js")
_COMPONENTS_MATCH = re.compile(
    r"""
        (?:^|\s) const \s+ (%s) \s* = \s* [^{]+ {
            (?:.*?,)? \s*
            components: \s* {
                \s* ([^}]+) \s*
            }
    """
    % "|".join(map(str.capitalize, SCENARIOS)),
    flags=re.DOTALL | re.VERBOSE,
)


@functools.lru_cache(maxsize=1)
def _parse_js_root_instances():
    scenarios = {}
    with open(_COMPONENTS_DEFS_FILE) as f:
        content = f.read()

    for scenario, compstr in _COMPONENTS_MATCH.findall(content):
        scenario = scenario.lower()
        components = {}

        for comp in map(str.strip, compstr.split(",")):
            if comp == "":
                continue

            name, obj = comp.split(":")
            name = name.strip().strip("\"'")
            obj = obj.strip()

            if obj.endswith("View"):
                continue

            components[name] = obj

        scenarios[scenario] = components
    return scenarios


def disclaimer(request):
    content = StaticContent.objects.get(name="Disclaimer")
    context = {
        "body": content.body if content else None,
        "seo": get_seo_context(
            request, title=content.seo_title, description=content.seo_description
        ),
    }
    return render(request, "disclaimer.html", context)


def sandbox(request):
    return render(request, "sandbox.html")


def embed_sandbox(request, scenario=None, component=None, period="2014-2021"):
    components = _parse_js_root_instances()

    if scenario or component:
        try:
            components[scenario][component]
        except KeyError as e:
            raise Http404 from e

    return render(
        request,
        "embed_sandbox.html",
        context={
            "available_periods": {
                "2014-2021": components,
                "2009-2014": components,
            },
            "selected_period": period,
            "selected_scenario": scenario,
            "selected_component": component,
            "args": request.GET.urlencode(),
        },
    )


class FacetedSearchView(BaseFacetedSearchView):
    form_class = EeaFacetedSearchForm
    facet_rules = OrderedDict(BASE_FACETS)
    facet_kind = None
    order_field = None
    template_name = "search/main.html"
    paginate_by = 10
    page_sizes = (10, 25, 50, 100)
    context_object_name = "object_list"
    title = "Search"

    def __init__(self):
        super().__init__()
        self.facet_fields = self.facet_rules.keys()
        ModelFacetRules.init_reordering_rules()

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.update(
            {
                "facet_rules": self.facet_rules,
                "facet_kind": self.facet_kind,
            }
        )
        return kwargs

    def form_invalid(self, form):
        self.queryset = form.search()
        return super().form_invalid(form)

    def get_paginate_by(self, queryset):
        # Only allow the sizes offered in the UI, anything else would error out
        try:
            paginate_by = int(self.request.GET.get("paginate_by", self.paginate_by))
        except ValueError:
            return self.paginate_by
        return paginate_by if paginate_by in self.page_sizes else self.paginate_by

    def reorder_facets(self, facets):
        for facet, order in ModelFacetRules.REORDER_FACETS.items():
            if facet in facets:
                facets[facet] = sorted(
                    facets[facet], key=lambda x: order.get(x[0]) or 99
                )
        # Special case for Country, refs #413
        if "country" in facets:
            facets["country"] = sorted(
                facets["country"],
                key=lambda x: COUNTRY_SORT_BOOST.get(x[0], 10) * 255 + ord(x[0][0]),
            )

    def filter_facets(self, facet_fields, form_facets):
        if form_facets["financial_mechanism_ss"]:
            fms = set(form_facets["financial_mechanism_ss"])
            # Narrow sectors and programme areas
            facet_fields["priority_sector_ss"] = [
                (x[0], x[1])
                for x in facet_fields["priority_sector_ss"]
                if len(ModelFacetRules.SECTORS_FMS[x[0]] & fms)
            ]
            facet_fields["programme_area_ss"] = [
                (x[0], x[1])
                for x in facet_fields["programme_area_ss"]
                if len(ModelFacetRules.AREAS_FMS[x[0]] & fms)
            ]
        if form_facets["priority_sector_ss"]:
            sectors = set(form_facets["priority_sector_ss"])
            facet_fields["programme_area_ss"] = [
                (x[0], x[1])
                for x in facet_fields["programme_area_ss"]
                if len(ModelFacetRules.AREAS_SECTORS[x[0]] & sectors)
            ]
            # also filter fm facet if sector is selected
            fms = [fm for x in sectors for fm in ModelFacetRules.SECTORS_FMS[x]]
            facet_fields["financial_mechanism_ss"] = [
                (x[0], x[1])
                for x in facet_fields["financial_mechanism_ss"]
                if x[0] in fms
            ]
        if form_facets["programme_area_ss"]:
            areas = set(form_facets["programme_area_ss"])
            fms = [fm for x in areas for fm in ModelFacetRules.AREAS_FMS[x]]
            sectors = [ps for x in areas for ps in ModelFacetRules.AREAS_SECTORS[x]]
            facet_fields["financial_mechanism_ss"] = [
                (x[0], x[1])
                for x in facet_fields["financial_mechanism_ss"]
                if x[0] in fms
            ]
            facet_fields["priority_sector_ss"] = [
                (x[0], x[1])
                for x in facet_fields["priority_sector_ss"]
                if x[0] in sectors
            ]

        # Note: outcomes are still not filtered by FM
        # see programme PL04, outcome PA4101

    def get_context_data(self, *args, **kwargs):
        objls = kwargs.pop("object_list", self.queryset)
        ctx = super().get_context_data(object_list=objls, **kwargs)

        # Add donor and beneficiary states - need to check if show flag
        states = list(
            State.objects.exclude(code__in=("IN", "XX")).values_list(
                "name",
                flat=True,
            )
        )
        # states.extend(['Liechtenstein', 'Norway', 'Iceland'])
        states.extend(utils.EEA_DONOR_STATES.keys())
        ctx["states_with_flags"] = states

        ctx["page_sizes"] = self.page_sizes

        ctx["query"] = [
            (key, value)
            for key in self.request.GET
            for value in self.request.GET.getlist(key)
        ]
        ctx["kind"] = self.facet_kind
        ctx["facet_rules"] = self.facet_rules

        facet_fields = self.queryset.facet_counts()["fields"]
        # Custom sorting of some facets, refs #326
        self.reorder_facets(facet_fields)
        # Custom filtering of PS/PA facets, refs #329
        self.filter_facets(facet_fields, kwargs["form"].facets)

        export_url = reverse(f"frontend:{self.facet_kind.lower()}_export")
        # Exports always contain the full result set, so leave out pagination.
        # Otherwise crawlers trigger an expensive export from every results page.
        export_params = self.request.GET.copy()
        export_params.pop("page", None)
        export_params.pop("paginate_by", None)
        ctx["export_url"] = export_url + "?" + export_params.urlencode()
        ctx["seo"] = get_seo_context(self.request, title=self.title)

        return ctx

    def get_queryset(self):
        # Override default settings
        qs = super(BaseFacetedSearchMixin, self).get_queryset()
        for field in self.facet_fields:
            qs = qs.facet(
                field,
                min_doc_count=FACET_MIN_COUNT,
                size=FACET_LIMIT,
            )
        if self.order_field:
            qs = qs.order_by(self.order_field)
        return qs


class BilateralInitiativesSearchView(FacetedSearchView):
    facet_rules = BILATERAL_INITIATIVE_FACETS
    facet_kind = "BilateralInitiative"
    order_field = "code"
    title = "Search Bilateral Initiatives"


class ProgrammeFacetedSearchView(FacetedSearchView):
    facet_rules = PROGRAMME_FACETS
    facet_kind = "Programme"
    order_field = "code"
    title = "Search Programmes"

    def get_context_data(self, *args, **kwargs):
        ctx = super().get_context_data(*args, **kwargs)
        # Add more utilities
        areas_dict = dict(
            ProgrammeArea.objects.all().values_list(
                "name",
                "priority_sector__name",
            )
        )
        # Group programme areas by sector
        for obj in ctx["object_list"]:
            areas_by_sector = defaultdict(list)
            for area in obj.programme_area_ss:
                areas_by_sector[areas_dict[area]].append(area)
            obj.areas_by_sector = areas_by_sector
        return ctx


class ProjectFacetedSearchView(FacetedSearchView):
    facet_rules = PROJECT_FACETS
    facet_kind = "Project"
    order_field = "code"
    title = "Search Projects"


class OrganisationFacetedSearchView(FacetedSearchView):
    facet_rules = ORGANISATION_FACETS
    facet_kind = "Organisation"
    order_field = "-role_max_priority_code"
    title = "Search Organisations"

    def get_context_data(self, *args, **kwargs):
        ctx = super().get_context_data(*args, **kwargs)

        # Group programmes and projects by organisation roles
        for res in ctx["object_list"]:
            d = defaultdict(list)
            if not res.object:
                # inconsistent index, obj deleted from db but present in the index
                logger.warning("Inconsistent object in index: %s", res.id)
                continue
            org_roles = res.object.roles.all()
            for org_role in org_roles:
                role_name = org_role.role_name
                if org_role.programme and org_role.programme.is_tap:
                    continue
                prg_or_prj = org_role.programme
                if org_role.project:
                    prg_or_prj = org_role.project
                if prg_or_prj:
                    d[role_name].append(
                        {
                            "name": "{} - {}".format(prg_or_prj.code, prg_or_prj.name),
                            "url": prg_or_prj.url,
                        }
                    )
            for role, plist in d.items():
                # Sort programmes and projects
                d[role] = sorted(plist, key=lambda p: p["name"])
            # Sort by role name
            res.prep_roles = OrderedDict(
                sorted(d.items(), key=lambda item: ORG_ROLE_SORT.get(item[0], 99))
            )
        return ctx


class NewsFacetedSearchView(FacetedSearchView):
    facet_rules = NEWS_FACETS
    facet_kind = "News"
    order_field = "-created_dt"
    title = "Search News"


class FacetedExportView(FacetedSearchView):
    export_fields = {}

    def type_format_field(self, raw_value):
        if not raw_value:
            return ""
        if isinstance(raw_value, datetime):
            return raw_value.strftime("%d %B %Y")
        try:
            return float(raw_value)
        except ValueError:
            pass
        return raw_value

    def format_field(self, raw_field):
        if isinstance(raw_field, list):
            return "\n".join([self.type_format_field(item) for item in raw_field])
        return self.type_format_field(raw_field)

    def get_export_data(self, form):
        count = form.search().count()
        queryset = form.search().values_list(*self.export_fields.keys())

        # XXX Manually execute the query and get the results as Haystack will
        # XXX default to paginating the responses (in batches of 10)
        # XXX See undocumented setting haystack.constants.ITERATOR_LOAD_PER_QUERY
        queryset.query.set_limits(0, count)
        results = queryset.post_process_results(queryset.query.get_results())

        for row in results:
            for i in range(len(row)):
                row[i] = self.format_field(row[i])
        return results

    def form_valid(self, form):
        data = self.get_export_data(form)
        name = self.facet_kind
        sheet = Sheet(data, name=name, colnames=list(self.export_fields.values()))
        stream = io.BytesIO()
        stream = sheet.save_to_memory("xlsx", stream)
        response = HttpResponse(stream.read())
        response["Content-Type"] = (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        response["Content-Disposition"] = 'attachment; filename="{0}.xlsx"'.format(name)
        return response


class BilateralInitiativeFacetedExportView(FacetedExportView):
    export_fields = OrderedDict(
        [
            ("code", "Code"),
            ("title", "Bilateral Initiative name"),
            ("financial_mechanism_ss", "Financial mechanism"),
            ("priority_sector_ss", "Sector"),
            ("programme_area_ss", "Programme area"),
            ("state_name", "Beneficiary state"),
            ("programme_status", "Programme status"),
        ]
    )
    facet_kind = "BilateralInitiative"
    facet_rules = BILATERAL_INITIATIVE_FACETS
    order_field = BilateralInitiativesSearchView.order_field


class ProgrammeFacetedExportView(FacetedExportView):
    export_fields = OrderedDict(
        [
            ("code", "Case number"),
            ("name", "Programme name"),
            ("financial_mechanism_ss", "Financial mechanism"),
            ("priority_sector_ss", "Sector"),
            ("programme_area_ss", "Programme area"),
            ("state_name", "Beneficiary state"),
            ("programme_status", "Programme status"),
            ("grant", "Grant"),
            ("outcome_ss", "Outcome"),
            ("url", "Url"),
        ]
    )
    facet_kind = "Programme"
    facet_rules = PROGRAMME_FACETS
    order_field = ProgrammeFacetedSearchView.order_field


class ProjectFacetedExportView(FacetedExportView):
    export_fields = OrderedDict(
        {
            "code": "Case number",
            "name": "Project name",
            "financial_mechanism_ss": "Financial mechanism",
            "priority_sector_ss": "Sector",
            "programme_area_ss": "Programme area",
            "state_name": "Beneficiary state",
            "programme_status": "Programme status",
            "project_status": "Project status",
            "grant": "Grant",
            "outcome_ss": "Outcome",
            "geotarget": "Project region or city",
            "theme_ss": "Project theme",
            "url": "Url",
        }
    )
    facet_kind = "Project"
    facet_rules = PROJECT_FACETS
    order_field = ProjectFacetedSearchView.order_field


class OrganisationFacetedExportView(FacetedExportView):
    export_fields = OrderedDict(
        [
            ("org_name", "Name"),
            ("country", "Country"),
            ("city", "City"),
            ("role_ss", "Organisation role"),
            ("org_type_category", "Organisation category"),
            ("org_type", "Organisation sub category"),
            ("financial_mechanism_ss", "Financial mechanism"),
            ("priority_sector_ss", "Sector"),
            ("programme_area_ss", "Programme area"),
            ("state_name", "Beneficiary state"),
            ("programme_status", "Programme status"),
            ("project_name", "Project name"),
            ("project_status", "Project status"),
        ]
    )
    facet_kind = "Organisation"
    facet_rules = ORGANISATION_FACETS
    order_field = OrganisationFacetedSearchView.order_field


class NewsFacetedExportView(FacetedExportView):
    export_fields = OrderedDict(
        [
            ("name", "Title"),
            ("created_dt", "Date"),
            ("financial_mechanism_ss", "Financial mechanism"),
            ("priority_sector_ss", "Sector"),
            ("programme_area_ss", "Programme area"),
            ("state_name", "Beneficiary state"),
            ("programme_name", "Programme"),
            ("programme_status", "Programme status"),
            ("project_name", "Project"),
            ("project_status", "Project status"),
            ("theme_ss", "Project theme"),
            ("geotarget", "Project region or city"),
            ("url", "Url"),
        ]
    )
    facet_kind = "News"
    facet_rules = NEWS_FACETS
    order_field = NewsFacetedSearchView.order_field


class _TypeaheadFacetedSearchView(object):
    form_class = EeaAutoFacetedSearchForm
    template_name = None
    results_limit = 10

    def get(self, request, *args, **kwargs):
        # auto_name is sent by the select2 widget on the search page; direct hits
        # (bots, stale links) may omit it or pass an arbitrary field name.
        if request.GET.get("auto_name") not in self.facet_rules:
            return HttpResponseBadRequest("Missing or invalid auto_name")
        return super().get(request, *args, **kwargs)

    def get_context_data(self, *args, **kwargs):
        # override so that it won't paginate queryset
        return {"form": kwargs["form"]}

    def get_data(self, context):
        form = context["form"]
        facets = []
        search_terms = form.auto_value.lower().split()
        # all auto fields are collections and ES returns *all* the values in the collection
        # corresponding to one document, if one of them matches the search term
        for value, count in self.queryset.facet_counts()["fields"][form.auto_name]:
            if all(term in value.lower() for term in search_terms):
                facets.append((value, count))

        paginator = Paginator(facets, self.results_limit)
        page = self.request.GET.get("page", 1)
        try:
            facets = paginator.page(page)
        except PageNotAnInteger, EmptyPage:
            page = 1
            facets = paginator.page(1)

        return {
            "results": [
                {"id": facet, "text": "{0} ({1})".format(facet, count)}
                for facet, count in facets
            ],
            "results_for": form.auto_name,
            "total_count": paginator.count,
            "page": page,
            "pagination": {"more": int(page) < paginator.num_pages},
        }

    def render_to_response(self, context, **response_kwargs):
        return JsonResponse(self.get_data(context), **response_kwargs)


class ProgrammeTypeaheadFacetedSearchView(
    _TypeaheadFacetedSearchView, ProgrammeFacetedSearchView
):
    pass


class ProjectTypeaheadFacetedSearchView(
    _TypeaheadFacetedSearchView, ProjectFacetedSearchView
):
    pass


class OrganisationTypeaheadFacetedSearchView(
    _TypeaheadFacetedSearchView, OrganisationFacetedSearchView
):
    pass


class NewsTypeaheadFacetedSearchView(
    _TypeaheadFacetedSearchView, NewsFacetedSearchView
):
    pass


class EmbedComponent(TemplateView):
    content_type = "text/javascript"
    template_name = "embed.js.jinja"
    template_engine = "jinja2"
    # TODO: must not cache

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        period = kwargs.get("period", "2014-2021")
        scenario = context["scenario"]
        component = context["component"]

        obj = f"window.Dataviz.{scenario.title()}.components.{component}"

        jsfiles = []
        cssfiles = []
        assets = load_manifest()
        if settings.DEBUG:
            origin = "http://localhost:3000"
        else:
            origin = f"{self.request.scheme}://{self.request.get_host()}"

        for name, asset in assets.items():
            url = f"{origin}/{name}" if settings.DEBUG else f"{origin}/{asset}"

            if name.endswith(".js"):
                jsfiles.append(url)
            elif name.endswith(".css"):
                cssfiles.append(url)

        api_name = "api:" + scenario
        if scenario == "compare":
            api_name = "api:grants"

        datasource_periods = [period]
        props = {
            "datasource": self.request.build_absolute_uri(reverse(api_name)),
            "period": period,
            "origin": origin,
            "embedScenario": scenario,
        }

        # this is ugly, nasty and not nice
        if component == "bilateral_initiatives_chart":
            props["datasource"] = self.request.build_absolute_uri(
                reverse("api:bilateral-initiatives")
            )
        elif component == "overview_results":
            props["datasource"] = self.request.build_absolute_uri(
                reverse("api:indicators")
            )

        if component == "funding_by_period_chart" or (
            scenario == "compare" and component == "beneficiaries"
        ):
            datasource_periods = [
                "2004-2009",
                "2009-2014",
                "2014-2021",
            ]
        elif scenario == "goals" and component == "xmap":
            props["detailsDatasource"] = self.request.build_absolute_uri(
                reverse("api:sdg-beneficiary-detail", args=("XX",))
            )
        elif scenario in ("grants", "projects") and component == "xmap":
            props["detailsDatasource"] = self.request.build_absolute_uri(
                reverse("api:%s-beneficiary-detail" % scenario, args=("XX",))
            )
        elif scenario in ("partners", "projects") and component == "projects":
            props["detailsDatasource"] = self.request.build_absolute_uri(
                reverse("api:project-list")
            )
        elif scenario in ("partners", "projects") and component == "sidebar":
            props["projectsDatasource"] = self.request.build_absolute_uri(
                reverse("api:project-list")
            )

        if component == "sidebar":
            props["indicatorsDatasource"] = self.request.build_absolute_uri(
                reverse("api:indicators")
            )

        context.update(
            {
                "jsfiles": jsfiles,
                "cssfiles": cssfiles,
                "object": obj,
                "props": props,
                "datasourcePeriods": datasource_periods,
                "opts": dict(self.request.GET.items()),
                "embedurl": self.request.build_absolute_uri(),
                "randomness": utils.mkrandstr(),
            }
        )
        return context


class RobotsView(View):
    def get(self, request, *args, **kwargs):
        test_settings = [
            "Disallow: /",
        ]

        prod_settings = [
            "User-agent: *",
            "Crawl-delay: 10",
            "Disallow: /assets/",
            "Disallow: /api/",
            "Disallow: /embed/",
            "Disallow: /search/export/",
        ]

        if settings.DEBUG:
            robots = "\n".join(test_settings)
        else:
            robots = "\n".join(prod_settings)

        return HttpResponse(robots, content_type="text/plain; charset=utf8")
