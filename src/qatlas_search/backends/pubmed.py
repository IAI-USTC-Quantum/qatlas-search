"""PubMed backend — free; an optional key raises NCBI's rate limit.

Two-step E-utilities round-trip: ``esearch`` finds PMIDs in relevance
order, ``efetch`` returns the full records (title, abstract, authors,
journal, ids) as XML in a single batch. The relevance order of the id
list is re-applied after parsing because efetch answers in batch order.

``pubmed_api_key`` (free, any NCBI account) lifts the per-IP limit from
3 to 10 req/s; ``tool``/``email`` identify us per NCBI etiquette.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

from qatlas_search.backends.base import CATEGORY_ACADEMIC, COST_MEDIUM, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"


def _local(tag: str) -> str:
    """Strip an XML namespace: '{uri}Article' -> 'Article'."""
    return tag.rsplit("}", 1)[-1]


def _first_local(el: ET.Element, name: str) -> ET.Element | None:
    """First descendant (or the element itself) whose local name matches."""
    for node in el.iter():
        if _local(node.tag) == name:
            return node
    return None


def _children_local(el: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in el if _local(c.tag) == name]


class PubmedBackend(Backend):
    name = "pubmed"
    label = "PubMed"
    category = CATEGORY_ACADEMIC
    requires_key = False
    key_setting = "pubmed_api_key"  # optional: raises the rate limit
    cost_tier = COST_MEDIUM  # two round-trips (esearch -> efetch)

    def _base_params(self, settings: Settings) -> dict:
        params = {"tool": "qatlas-search"}
        email = settings.crossref_email or settings.openalex_email
        if email:
            params["email"] = email
        if settings.pubmed_api_key:
            params["api_key"] = settings.pubmed_api_key
        return params

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        try:
            resp = self._get(
                settings,
                f"{_EUTILS}/esearch.fcgi",
                params={
                    **self._base_params(settings),
                    "db": "pubmed",
                    "term": query.text,
                    "retmax": query.max_results,
                    "retmode": "json",
                    "sort": "relevance",
                },
            )
            ids = (resp.json().get("esearchresult") or {}).get("idlist") or []
            if not ids:
                return []
            resp = self._get(
                settings,
                f"{_EUTILS}/efetch.fcgi",
                params={
                    **self._base_params(settings),
                    "db": "pubmed",
                    "id": ",".join(ids),
                    "retmode": "xml",
                },
            )
            pairs = self._parse(resp.text)
            # efetch answers in id-batch order; restore esearch relevance.
            order = {pmid: i for i, pmid in enumerate(ids)}
            pairs.sort(key=lambda kv: order.get(kv[0], len(order)))
            return [p for _, p in pairs]
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, xml_text: str) -> list[tuple[str, Paper]]:
        """Parse a PubmedArticleSet; returns (pmid, Paper) pairs so the
        caller can re-apply the esearch order."""
        root = ET.fromstring(xml_text)
        out: list[tuple[str, Paper]] = []
        rank = 0
        for art in root.iter():
            if _local(art.tag) != "PubmedArticle":
                continue
            rank += 1
            citation = _first_local(art, "MedlineCitation")
            if citation is None:
                continue
            pmid = citation.get("PMID") or ""
            title_el = _first_local(art, "ArticleTitle")
            title = " ".join("".join(title_el.itertext()).split()) if title_el is not None else ""
            if not title:
                continue
            abstract_parts: list[str] = []
            abstract_el = _first_local(art, "Abstract")
            if abstract_el is not None:
                for part in _children_local(abstract_el, "AbstractText"):
                    text = " ".join("".join(part.itertext()).split())
                    if text:
                        label = part.get("Label")
                        abstract_parts.append(f"{label}: {text}" if label else text)
            authors: list[str] = []
            author_list = _first_local(art, "AuthorList")
            if author_list is not None:
                for author in _children_local(author_list, "Author"):
                    last = _first_local(author, "LastName")
                    fore = _first_local(author, "ForeName")
                    name = " ".join(
                        t for t in ((fore.text or "") if fore is not None else "",
                                    (last.text or "") if last is not None else "")
                        if t
                    )
                    if name:
                        authors.append(name)
            doi = None
            year = None
            id_list = _first_local(art, "ArticleIdList")
            if id_list is not None:
                for article_id in id_list.iter():
                    if _local(article_id.tag) != "ArticleId":
                        continue
                    if article_id.get("IdType") == "doi":
                        doi = (article_id.text or "").strip() or None
                    elif article_id.get("IdType") == "pubmed" and not pmid:
                        pmid = (article_id.text or "").strip()
            pub_date = _first_local(art, "PubDate")
            if pub_date is not None:
                year_el = _first_local(pub_date, "Year")
                if year_el is not None and year_el.text and year_el.text[:4].isdigit():
                    year = int(year_el.text[:4])
                elif (pub_date.text or "")[:4].isdigit():  # Medline format "2020 Jan"
                    year = int((pub_date.text or "")[:4])
            venue = None
            journal = _first_local(art, "Journal")
            if journal is not None:
                jtitle = _first_local(journal, "Title")
                if jtitle is not None and jtitle.text:
                    venue = jtitle.text
            out.append(
                (
                    pmid,
                    Paper(
                        title=title,
                        authors=authors,
                        year=year,
                        abstract=" ".join(abstract_parts) or None,
                        venue=venue,
                        url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else None,
                        doi=doi,
                        source=self.name,
                        raw_rank=rank,
                    ),
                )
            )
        return out
