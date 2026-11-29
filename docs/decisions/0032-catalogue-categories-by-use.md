# ADR-0032 — Catalogue categories by use

**Status:** Accepted · 2026-11-29

## Context

Buyers look for a use such as watching a film or making a video. A subscription can cover more than one use, as YouTube Premium does for video and music. The catalogue had four categories, each with its own styling embedded in storefront templates and CSS.

## Decision

A product has a required main category and can have additional categories. Any of its categories can list it when it is for sale. The main category supplies the product breadcrumb, structured data, the category tint on its detail page, and the home shelf. The product and category URLs stay stable.

The panel sets each category's icon, colour token and built-in illustration independently of its slug. Fixed tones keep banner text and interactive elements readable. Categories remain flat.

## Alternatives considered

A category tree suits a larger catalogue with distinct sub-groups. Revisit it when a category has enough products to justify that split. A single membership table with a main flag would require an extra rule to guarantee a main membership for every product. The existing required foreign key already gives that guarantee, and additional memberships can be added independently.

## Migration and rollback

The data migration reuses the four original category rows, creates the new categories and assigns existing products by slug. The database is backed up before running it. The migration records the earlier values it changes so its reverse restores the original entries and removes the memberships it added. Later edits and category rows still in use are preserved when reversing the data. Reversing the schema removes support for additional categories and their visual choices. Orders retain the category facts recorded at purchase.
