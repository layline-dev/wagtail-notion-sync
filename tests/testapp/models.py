"""Page models for the test project.

Two article types with different StreamFields, a person page and a topic
page for page references, tags, an image FK and a rich-text field.
"""

from django.db import models
from modelcluster.contrib.taggit import ClusterTaggableManager
from modelcluster.fields import ParentalKey, ParentalManyToManyField
from taggit.models import TaggedItemBase
from wagtail import blocks
from wagtail.admin.panels import FieldPanel
from wagtail.fields import RichTextField, StreamField
from wagtail.images.blocks import ImageChooserBlock
from wagtail.models import Page

from wagtail_notion_sync.body import NotionBodyBlock, color_features


class HomePage(Page):
    pass


class BlogIndexPage(Page):
    pass


class PersonPage(Page):
    pass


class TopicPage(Page):
    pass


class BlogPostTag(TaggedItemBase):
    content_object = ParentalKey(
        "testapp.BlogPost", on_delete=models.CASCADE, related_name="tagged_items"
    )


class BlogPost(Page):
    dek = models.CharField(max_length=255, blank=True)
    published_date = models.DateField(null=True, blank=True)
    author = models.ForeignKey(
        PersonPage,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    topics = ParentalManyToManyField(TopicPage, blank=True, related_name="+")
    tags = ClusterTaggableManager(through=BlogPostTag, blank=True)
    hero_image = models.ForeignKey(
        "wagtailimages.Image",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    featured = models.BooleanField(default=False)
    body = StreamField(NotionBodyBlock(), blank=True)

    content_panels = [
        *Page.content_panels,
        FieldPanel("dek"),
        FieldPanel("published_date"),
        FieldPanel("author"),
        FieldPanel("topics"),
        FieldPanel("tags"),
        FieldPanel("hero_image"),
        FieldPanel("featured"),
        FieldPanel("body"),
    ]


class ColorBody(blocks.StreamBlock):
    text = blocks.RichTextBlock(features=["bold", "italic", "link", *color_features()])
    pair = blocks.StructBlock(
        [
            # A child named "id" is content, not a structural ID.
            ("id", blocks.CharBlock(required=False)),
            ("label", blocks.CharBlock(required=False)),
        ]
    )
    points = blocks.ListBlock(blocks.CharBlock())
    picture = ImageChooserBlock()


class Article(Page):
    summary = RichTextField(features=["bold", "italic", "link"], blank=True)
    body = StreamField(ColorBody(), blank=True)

    content_panels = [
        *Page.content_panels,
        FieldPanel("summary"),
        FieldPanel("body"),
    ]
