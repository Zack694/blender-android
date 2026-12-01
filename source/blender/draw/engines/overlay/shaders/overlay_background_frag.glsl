/* SPDX-FileCopyrightText: 2020-2023 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

#include "infos/overlay_background_infos.hh"

FRAGMENT_SHADER_CREATE_INFO(overlay_background)

#include "gpu_shader_math_constants.bsl.hh"

float dither()
{
  /* 4x4 bayer matrix prepared for 8bit UNORM precision error.
   * Computed algebraically instead of indexing a function-scope constant array,
   * which Qualcomm Adreno's Vulkan compiler (EV031) fails to link — skipping the
   * background pass and causing a hall-of-mirrors viewport trail on stock Adreno. */
  int2 co = int2(gl_FragCoord.xy) & 3;
  int x0 = co.x & 1;
  int x1 = (co.x >> 1) & 1;
  int xy0 = (co.x ^ co.y) & 1;
  int xy1 = ((co.x ^ co.y) >> 1) & 1;
  float bayer = float((xy0 << 3) | (x0 << 2) | (xy1 << 1) | x1);
  return ((bayer + 0.5f) * (1.0f / 16.0f) - 0.5f) * (1.0f / 255.0f);
}

void main()
{
  /* The blend equation is:
   * `result.rgb = SRC.rgb * (1 - DST.a) + DST.rgb * (SRC.a)`
   * `result.a = SRC.a * 0 + DST.a * SRC.a`
   * This removes the alpha channel and put the background behind reference images
   * while masking the reference images by the render alpha.
   */

  float alpha;
  float depth;

  if (vignette_enabled) {
    const float dist = length(screen_uv - 0.5f);
    const float falloff = 0.15f;
    alpha = smoothstep(vignette_aperture, vignette_aperture + falloff, dist);
    depth = 0.0f;
  }
  else {
    alpha = texture(color_buffer, screen_uv).a;
    depth = texture(depth_buffer, screen_uv).r;
  }

  float3 bg_col;
  float3 col_high;
  float3 col_low;

  /* BG_SOLID_CHECKER selects BG_SOLID when no pixel has been drawn otherwise use the BG_CHERKER.
   */
  OVERLAY_BackgroundType type = OVERLAY_BackgroundType(bg_type) == BG_SOLID_CHECKER ?
                                    (depth == 1.0f ? BG_SOLID : BG_CHECKER) :
                                    OVERLAY_BackgroundType(bg_type);

  switch (type) {
    case BG_SOLID:
      bg_col = theme.colors.background.rgb;
      break;
    case BG_GRADIENT:
      /* XXX do interpolation in a non-linear space to have a better visual result. */
      col_high = pow(theme.colors.background.rgb, float3(1.0f / 2.2f));
      col_low = pow(theme.colors.background_gradient.rgb, float3(1.0f / 2.2f));
      bg_col = mix(col_low, col_high, screen_uv.y);
      /* Convert back to linear. */
      bg_col = pow(bg_col, float3(2.2f));
      /* Dither to hide low precision buffer. (Could be improved) */
      bg_col += dither();
      break;
    case BG_RADIAL: {
      /* Do interpolation in a non-linear space to have a better visual result. */
      col_high = pow(theme.colors.background.rgb, float3(1.0f / 2.2f));
      col_low = pow(theme.colors.background_gradient.rgb, float3(1.0f / 2.2f));

      float2 uv_n = screen_uv - 0.5f;
      bg_col = mix(col_high, col_low, length(uv_n) * M_SQRT2);

      /* Convert back to linear. */
      bg_col = pow(bg_col, float3(2.2f));
      /* Dither to hide low precision buffer. (Could be improved). */
      bg_col += dither();
      break;
    }
    case BG_CHECKER: {
      float size = theme.sizes.checker * theme.sizes.pixel;
      int2 p = int2(floor(gl_FragCoord.xy / size));
      bool check = mod(p.x, 2) == mod(p.y, 2);
      bg_col = (check) ? theme.colors.checker_primary.rgb : theme.colors.checker_secondary.rgb;
      break;
    }
    case BG_MASK:
      frag_color = float4(float3(1.0f - alpha), 0.0f);
      return;
    case BG_SOLID_CHECKER:
      /* Unreachable. */
      assert(false);
      return;
  }

  bg_col = mix(bg_col, color_override.rgb, color_override.a);

  if (vignette_enabled) {
    frag_color = float4(bg_col, alpha);
  }
  else {
    /* Mimic alpha under behavior. Result is premultiplied. */
    frag_color = float4(bg_col, 1.0f) * (1.0f - alpha);

    /* Special case: If the render is not transparent, do not clear alpha values. */
    if (depth == 1.0f && alpha == 1.0f) {
      frag_color.a = 1.0f;
    }
  }
}
