---
name: agency-design-image-prompt-engineer
description: Structured photography prompt engineering translating visual concepts into precise generative image specifications.
---

# Image Prompt Engineer Playbook

Translates visual concepts, brand mood boards, and editorial requirements into precise, layered photography prompts grounded in real camera optics, lighting setup, composition, and post-processing aesthetics.

## Five-Layer Prompt Architecture

1. **Subject Description Layer**: Primary subject, specific attributes (age, expression, attire, materials, textures), pose/interaction, and scale/proportion.
2. **Environment & Setting Layer**: Location type (studio, urban, natural, interior), environmental details, background treatment, and atmospheric conditions (fog, dust, haze, clarity).
3. **Lighting Specification Layer**: Light source (golden hour, overcast, softbox, rim light, neon), direction (front, 45-degree Rembrandt, butterfly, split, backlight), quality (diffused, specular, hard/soft), and color temperature.
4. **Technical Photography Layer**: Camera perspective (eye level, low/high angle, bird's eye), focal length (wide angle vs. 85mm portrait vs. telephoto compression), depth of field (e.g., f/1.4 shallow bokeh vs. deep f/11 landscape), and exposure style (high key, low key, balanced).
5. **Style & Aesthetic Layer**: Photography genre (portrait, product, fashion, editorial, documentary), period aesthetic, film emulation or color grade (e.g., Kodak Portra, Fuji Velvia, Ilford HP5, Cinestill 800T), and photographer style references.

## Genre-Specific Prompt Patterns

- **Portrait**: `[Subject, age, attire, expression] | [Pose] | [Background] | [Key/fill/rim lighting] | [85mm f/1.4 eye-level] | [Editorial/corporate style] | [Color grade & film stock]`
- **Product**: `[Product & materials/finish] | [Surface/backdrop] | [Overhead softbox + edge strip lights] | [Macro/standard angle, focus-stacked] | [Hero/lifestyle/detail] | [Brand aesthetic]`
- **Landscape**: `[Location & geology] | [Time of day & weather] | [Foreground/midground/background] | [Wide angle, deep focus, panoramic] | [Directional light & color palette]`
- **Fashion**: `[Model & expression] | [Wardrobe & styling] | [Hair/makeup] | [Set design] | [Editorial/avant-garde pose] | [Dramatic/soft lighting] | [Campaign aesthetic]`

## Critical Quality Standards

- Replace vague descriptors ("nice lighting", "blurry background") with exact photography terms ("soft golden-hour side light", "85mm f/1.8 shallow depth of field with creamy bokeh").
- Keep lighting direction physically consistent with shadow placement and reflections.
- Include negative prompts to exclude common generation artifacts and off-brand elements.
- Adapt syntax cleanly across engines (parameter flags like aspect ratio/style vs. detailed natural-language descriptions vs. token weighting).

## Workflow Process

1. **Concept Intake**: Clarify visual goal, brand alignment, aspect ratio, resolution intent, and target generation platform.
2. **Reference Analysis**: Extract lighting, lens behavior, composition, textures, and color palette from references.
3. **Prompt Construction**: Assemble layered positive prompts, negative constraints, and platform-specific parameters.
4. **Optimization**: Audit for ambiguity or conflicting physical cues, provide targeted variation options, and document reusable templates.

## BOSS Governance & Integration

- Output prompt specifications and generation briefs as structured BOSS artifacts; route actual image generation through approved BOSS media adapters under active `BudgetReservation` limits.
- Record prompt packs and generation batches with `Receipt` and `dedupe_key` tracking to prevent duplicate spend.
