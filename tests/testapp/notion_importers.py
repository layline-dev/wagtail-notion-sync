"""Importers for the test project (autodiscovered like a site's own)."""

from tests.testapp.models import (
    Article,
    BlogIndexPage,
    BlogPost,
    HomePage,
    PersonPage,
    TopicPage,
)
from wagtail_notion_sync import PageImporter, StatusPolicy, prop, register
from wagtail_notion_sync.body import (
    BodyMapper,
    DefaultBodyMapper,
    MapContext,
    Node,
    Paragraph,
)


@register
class BlogImporter(PageImporter):
    key = "blog"
    label = "Blog posts"
    page_model = BlogPost
    parent = PageImporter.single_parent(BlogIndexPage)
    status = StatusPolicy(
        "Status", importable={"Ready", "Published"}, publishable={"Published"}
    )
    body_start = "divider"
    skip_sections = ("Review notes",)
    skip_titles = ("Template",)
    body_field = "body"
    body_mapper = DefaultBodyMapper
    fields = {
        "title": prop.title("Name"),
        "slug": prop.slug("Slug", source="Name"),
        "dek": prop.text("Excerpt"),
        "published_date": prop.date("Date"),
        "author": prop.page("Author", model=PersonPage),
        "topics": prop.pages("Topics", model=TopicPage),
        "tags": prop.multi_select("Tags"),
        "hero_image": prop.image("Hero"),
        "featured": prop.checkbox("Featured"),
    }


class ColorMapper(BodyMapper):
    """Paragraphs into the colour-enabled text block; nothing else."""

    def map(self, nodes: list[Node], ctx: MapContext) -> list[dict]:
        features = ctx.features("text")
        return [
            {"type": "text", "value": ctx.flow([node], features)}
            for node in nodes
            if isinstance(node, Paragraph)
        ]


@register
class ArticleImporter(PageImporter):
    key = "articles"
    label = "Articles"
    page_model = Article
    parent = PageImporter.single_parent(HomePage)
    body_field = "body"
    body_mapper = ColorMapper
    fields = {
        "title": prop.title("Name"),
        "summary": prop.rich_text("Summary"),
    }
