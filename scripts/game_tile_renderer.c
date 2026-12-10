#include <stdint.h>
#include <stdlib.h>
#include <math.h>

static inline float clampf(float v, float lo, float hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

static inline float smoothstepf(float edge0, float edge1, float x) {
    float t = clampf((x - edge0) / (edge1 - edge0), 0.0f, 1.0f);
    return t * t * (3.0f - 2.0f * t);
}

static inline uint8_t map_biome_code(uint16_t raw_biome) {
    switch (raw_biome) {
        case 1:   return 1; // Meadows
        case 2:   return 2; // Swamp
        case 4:   return 3; // Mountain
        case 8:   return 4; // Black Forest
        case 16:  return 5; // Plains
        case 32:  return 6; // Ashlands
        case 64:  return 7; // Deep North
        case 256: return 8; // Ocean
        case 512: return 9; // Mistlands
        default:  return 0; // None / Void
    }
}

// Authentic in-game biome color palette calibrated from Valheim gameplay
static inline void get_biome_pixel_color(uint16_t biome, float *r, float *g, float *b) {
    switch (biome) {
        case 1: // Meadows: warm golden olive / sage
            *r = 0.48f; *g = 0.49f; *b = 0.30f; break;
        case 2: // Swamp: deep dark earthy peat / chocolate mud
            *r = 0.19f; *g = 0.14f; *b = 0.12f; break;
        case 4: // Mountain: warm off-white parchment snow
            *r = 0.78f; *g = 0.72f; *b = 0.72f; break;
        case 8: // Black Forest: dark muted mossy olive
            *r = 0.24f; *g = 0.25f; *b = 0.16f; break;
        case 16: // Plains: warm golden tawny ochre savanna
            *r = 0.36f; *g = 0.27f; *b = 0.20f; break;
        case 32: // Ashlands: volcanic basalt / ember
            *r = 0.55f; *g = 0.20f; *b = 0.15f; break;
        case 64: // Deep North: glacial ice / crisp snow
            *r = 0.82f; *g = 0.84f; *b = 0.88f; break;
        case 512: // Mistlands: dark slate rock with violet mist
            *r = 0.26f; *g = 0.24f; *b = 0.28f; break;
        default: // Ocean / default
            *r = 0.45f; *g = 0.45f; *b = 0.45f; break;
    }
}

// Bilinear texture sampling with repeat wrapping (power of two width & height)
static inline void sample_tex_bilinear(
    const uint8_t *tex,
    int w, int h, int channels,
    float u, float v,
    float *out
) {
    u = u - floorf(u);
    v = v - floorf(v);

    float fx = u * (float)w - 0.5f;
    float fy = v * (float)h - 0.5f;
    int x0 = (int)floorf(fx);
    int y0 = (int)floorf(fy);
    float tx = fx - (float)x0;
    float ty = fy - (float)y0;

    int mask_x = w - 1;
    int mask_y = h - 1;

    int ix0 = x0 & mask_x;
    int ix1 = (x0 + 1) & mask_x;
    int iy0 = y0 & mask_y;
    int iy1 = (y0 + 1) & mask_y;

    const uint8_t *p00 = tex + (iy0 * w + ix0) * channels;
    const uint8_t *p10 = tex + (iy0 * w + ix1) * channels;
    const uint8_t *p01 = tex + (iy1 * w + ix0) * channels;
    const uint8_t *p11 = tex + (iy1 * w + ix1) * channels;

    float w00 = (1.0f - tx) * (1.0f - ty);
    float w10 = tx * (1.0f - ty);
    float w01 = (1.0f - tx) * ty;
    float w11 = tx * ty;

    for (int c = 0; c < channels; c++) {
        out[c] = (p00[c] * w00 + p10[c] * w10 + p01[c] * w01 + p11[c] * w11) * (1.0f / 255.0f);
    }
}

void extract_tile_heights(
    const uint8_t *raw,
    int tile_x,
    int tile_z,
    float *global_dem // 16384 x 16384 floats indexed [gx * 16384 + gz]
) {
    const int N = 1024;
    const int G = 16384;
    const int base_x = tile_x * N;
    const int base_z = tile_z * N;
    for (int tx = 0; tx < N; tx++) {
        float *dst_row = global_dem + (size_t)(base_x + tx) * G + base_z;
        const uint8_t *src_row = raw + (size_t)(tx * N) * 10;
        for (int tz = 0; tz < N; tz++) {
            dst_row[tz] = *(const float *)(src_row + tz * 10 + 2);
        }
    }
}

void render_game_tile_and_telemetry(
    const uint8_t *raw,
    const float *global_dem,
    int tile_x,
    int tile_z,
    const uint8_t *bg_tex,     // 256 x 256 x 3
    const uint8_t *fog_tex,    // 256 x 256 x 3
    const uint8_t *forest_tex, // 512 x 512 x 4
    const uint8_t *mtn_tex,    // 512 x 512 x 4
    const uint8_t *water_tex,  // 256 x 256 x 4
    const uint8_t *space_tex,  // 1024 x 1024 x 3
    const uint8_t *lava_tex,   // 1024 x 1024 x 1
    const uint8_t *cloud_tex,  // 1024 x 1024 x 4
    uint8_t *out_rgb,
    uint8_t *out_telem
) {
    const int N = 1024;
    const int G = 16384;

    const int norm_step = 16;
    const float normal_intensity = 4.0f;

    // Lighting vectors from minimap.mat
    const float l_dx = -1.0f;
    const float l_dy = 1.9f;
    const float l_dz = 1.86f;
    const float l_len = sqrtf(l_dx * l_dx + l_dy * l_dy + l_dz * l_dz);
    const float sdir_x = l_dx / l_len;
    const float sdir_y = l_dy / l_len;
    const float sdir_z = l_dz / l_len;

    const float water_color_r = 0.8428665f;
    const float water_color_g = 0.9372565f;
    const float water_color_b = 1.0917128f;

    const float water_deep_r = 0.3429931f;
    const float water_deep_g = 0.5337383f;
    const float water_deep_b = 0.7647059f;

    const float water_ash_r = 0.2078431f;
    const float water_ash_g = 0.2078431f;
    const float water_ash_b = 0.2078431f;

    const float water_ash_deep_r = 0.2235294f;
    const float water_ash_deep_g = 0.2509804f;
    const float water_ash_deep_b = 0.3686275f;

    const int base_x = tile_x * N;
    const int base_z = tile_z * N;

    for (int tx = 0; tx < N; tx++) {
        int gx = base_x + tx;
        int gx_prev = gx >= norm_step ? gx - norm_step : 0;
        float u = (float)gx / (float)G;

        for (int tz = 0; tz < N; tz++) {
            int gz = base_z + tz;
            int gz_prev = gz >= norm_step ? gz - norm_step : 0;
            float v = (float)gz / (float)G;

            int off = (tx * N + tz) * 10;
            uint16_t biome = *(const uint16_t *)(raw + off);
            float h = *(const float *)(raw + off + 2);
            float forest = *(const float *)(raw + off + 6);

            float wx = -12000.0f + (gx + 0.5f) * (24000.0f / (float)G);
            float wz = -12000.0f + (gz + 0.5f) * (24000.0f / (float)G);

            // 1. Mask values (Minimap.GetMaskColor)
            float mask_r = 0.0f;
            float mask_g = 0.0f;
            float mask_b = 0.0f;

            if (h < 29.5f) {
                // Authentic Valheim Ashlands boiling-sea arc centered at (0, +4000),
                // smoothly transitioning across the curved biome == 32 sea boundary (~12000m)
                float ash_dist = sqrtf(wx * wx + (wz - 4000.0f) * (wz - 4000.0f));
                mask_b = smoothstepf(11850.0f, 12550.0f, ash_dist);
            } else {
                if (biome == 1) { // Meadows
                    mask_r = (forest < 1.15f) ? 1.0f : 0.0f;
                } else if (biome == 16) { // Plains
                    mask_r = (forest < 0.80f) ? 1.0f : 0.0f;
                } else if (biome == 8) { // Black Forest
                    mask_r = 1.0f;
                } else if (biome == 512) { // Mistlands
                    mask_g = 1.0f - smoothstepf(1.10f, 1.30f, forest);
                } else if (biome == 32) { // Ashlands
                    mask_b = 1.0f;
                }
            }

            // 2. Normal and lighting calculation (from shader)
            float h_c = h;
            float h_left = global_dem[(size_t)gx_prev * G + gz];
            float h_down = global_dem[(size_t)gx * G + gz_prev];

            float nx = h_left - h_c;
            float ny = normal_intensity;
            float nz = h_down - h_c;

            float norm_r = 0.0f, norm_g = 1.0f, norm_b = 0.0f;
            if (h_c >= 29.5f) {
                float nlen = sqrtf(nx * nx + ny * ny + nz * nz);
                if (nlen > 1e-6f) {
                    norm_r = nx / nlen;
                    norm_g = ny / nlen;
                    norm_b = nz / nlen;
                }
            }

            float ndotl = norm_r * sdir_x + norm_g * sdir_y + norm_b * sdir_z;
            if (ndotl < 0.0f) ndotl = 0.0f;

            // Direct light: ndotl * 0.40f; Ambient light: base ~0.81
            float lit_r = 0.8088235f + ndotl * 0.40f;
            float lit_g = 0.8417851f + ndotl * 0.40f;
            float lit_b = 1.0000000f + ndotl * 0.40f;

            float col_r = 0.0f, col_g = 0.0f, col_b = 0.0f;

            if (h < 29.5f) {
                // ================= WATER BRANCH =================
                float s_bg[3];
                sample_tex_bilinear(bg_tex, 256, 256, 3, u * 5.0f, v * 5.0f, s_bg);

                if (biome == 2) {
                    // Swamp murky peat bog puddle (matches in-game 71, 57, 57)
                    float s_water[4];
                    sample_tex_bilinear(water_tex, 256, 256, 4, u * 80.0f, v * 80.0f, s_water);
                    float bw_r = s_bg[0] * 0.45f;
                    float bw_g = s_bg[1] * 0.48f;
                    float bw_b = s_bg[2] * 0.65f;
                    float wave_a = s_water[3] * 0.40f;
                    col_r = bw_r * (1.0f - wave_a) + 0.18f * wave_a;
                    col_g = bw_g * (1.0f - wave_a) + 0.14f * wave_a;
                    col_b = bw_b * (1.0f - wave_a) + 0.14f * wave_a;
                } else {
                    float s_fog[3];
                    sample_tex_bilinear(fog_tex, 256, 256, 3, u * 5.0f, v * 5.0f, s_fog);

                    // Mix background paper with neutral fog layer (50/50)
                    float paper_r = s_fog[0] * 0.5f + s_bg[0] * 0.5f;
                    float paper_g = s_fog[1] * 0.5f + s_bg[1] * 0.5f;
                    float paper_b = s_fog[2] * 0.5f + s_bg[2] * 0.5f;

                    float depth_factor = clampf((h - 9.5f) * 0.05f, 0.0f, 1.0f);
                    float shore_band = clampf((h - 29.0f) * -0.07142857f, 0.0f, 1.0f);

                    // Water base color
                    float w_norm_r = water_deep_r + (water_color_r - water_deep_r) * depth_factor;
                    float w_norm_g = water_deep_g + (water_color_g - water_deep_g) * depth_factor;
                    float w_norm_b = water_deep_b + (water_color_b - water_deep_b) * depth_factor;

                    float w_ash_r = water_ash_deep_r + (water_ash_r - water_ash_deep_r) * depth_factor;
                    float w_ash_g = water_ash_deep_g + (water_ash_g - water_ash_deep_g) * depth_factor;
                    float w_ash_b = water_ash_deep_b + (water_ash_b - water_ash_deep_b) * depth_factor;

                    float ash_t = mask_b;
                    float w_col_r = w_norm_r + (w_ash_r - w_norm_r) * ash_t;
                    float w_col_g = w_norm_g + (w_ash_g - w_norm_g) * ash_t;
                    float w_col_b = w_norm_b + (w_ash_b - w_norm_b) * ash_t;

                    // Base water tinted paper with canvas brightness boost
                    float bw_r = paper_r * w_col_r * 1.28f;
                    float bw_g = paper_g * w_col_g * 1.28f;
                    float bw_b = paper_b * w_col_b * 1.28f;

                    // Waves texture sampled at uv * 80.0
                    float s_water[4];
                    sample_tex_bilinear(water_tex, 256, 256, 4, u * 80.0f, v * 80.0f, s_water);

                    float wave_alpha = (1.0f - shore_band) * s_water[3];
                    col_r = bw_r * (1.0f - wave_alpha) + (bw_r * 0.70f) * wave_alpha;
                    col_g = bw_g * (1.0f - wave_alpha) + (bw_g * 0.70f) * wave_alpha;
                    col_b = bw_b * (1.0f - wave_alpha) + (bw_b * 0.72f) * wave_alpha;
                }

            } else {
                // ================= LAND BRANCH =================
                float s_bg[3];
                sample_tex_bilinear(bg_tex, 256, 256, 3, u * 40.0f, v * 40.0f, s_bg);

                float max_c = fmaxf(s_bg[0], fmaxf(s_bg[1], s_bg[2]));
                float min_c = fminf(s_bg[0], fminf(s_bg[1], s_bg[2]));
                float paper_lum = (max_c - min_c >= 0.0001f) ? max_c : s_bg[0];
                float paper_mod = 0.85f + 0.30f * (paper_lum / 0.56f);

                // Biome base color
                float bio_r, bio_g, bio_b;
                get_biome_pixel_color(biome, &bio_r, &bio_g, &bio_b);

                // Seamless biome boundary blending across 12 grid steps (~17m)
                const int step = 12;
                if (tx >= step && tx + step < N && tz >= step && tz + step < N) {
                    uint16_t b1 = *(const uint16_t *)(raw + ((tx + step) * N + tz) * 10);
                    uint16_t b2 = *(const uint16_t *)(raw + ((tx - step) * N + tz) * 10);
                    uint16_t b3 = *(const uint16_t *)(raw + (tx * N + (tz + step)) * 10);
                    uint16_t b4 = *(const uint16_t *)(raw + (tx * N + (tz - step)) * 10);
                    if (b1 != biome || b2 != biome || b3 != biome || b4 != biome) {
                        float c1_r, c1_g, c1_b; get_biome_pixel_color(b1, &c1_r, &c1_g, &c1_b);
                        float c2_r, c2_g, c2_b; get_biome_pixel_color(b2, &c2_r, &c2_g, &c2_b);
                        float c3_r, c3_g, c3_b; get_biome_pixel_color(b3, &c3_r, &c3_g, &c3_b);
                        float c4_r, c4_g, c4_b; get_biome_pixel_color(b4, &c4_r, &c4_g, &c4_b);
                        bio_r = (bio_r * 2.0f + c1_r + c2_r + c3_r + c4_r) * (1.0f / 6.0f);
                        bio_g = (bio_g * 2.0f + c1_g + c2_g + c3_g + c4_g) * (1.0f / 6.0f);
                        bio_b = (bio_b * 2.0f + c1_b + c2_b + c3_b + c4_b) * (1.0f / 6.0f);
                    }
                }

                // Open clearing in meadows gets a soft golden highlight
                if (biome == 1 && forest >= 1.15f) {
                    float clear_t = clampf((forest - 1.15f) * 2.0f, 0.0f, 1.0f);
                    bio_r += 0.04f * clear_t;
                    bio_g += 0.04f * clear_t;
                    bio_b += 0.01f * clear_t;
                }

                float land_r = bio_r * paper_mod;
                float land_g = bio_g * paper_mod;
                float land_b = bio_b * paper_mod;

                // Ashlands lava overlay
                if (mask_b > 0.0f) {
                    float s_lava[4];
                    sample_tex_bilinear(lava_tex, 1024, 1024, 1, u * 40.0f, v * 40.0f, s_lava);
                    float lava_val = s_lava[0];
                    float lava_t = clampf((h - 30.5f) * 0.20f, 0.0f, 1.0f) * mask_b;
                    float lcol_r = 0.594f + 0.40f * lava_val;
                    float lcol_g = 0.024f + 0.05f * lava_val;
                    float lcol_b = 0.0f;
                    land_r = land_r * (1.0f - lava_t) + lcol_r * lava_t;
                    land_g = land_g * (1.0f - lava_t) + lcol_g * lava_t;
                    land_b = land_b * (1.0f - lava_t) + lcol_b * lava_t;
                }

                // Mountain texture blend: snow plateau vs steep rock cliffs
                if (biome == 4 || h > 70.0f) {
                    float s_mtn[4];
                    sample_tex_bilinear(mtn_tex, 512, 512, 4, u * 70.0f, v * 70.0f, s_mtn);
                    float mtn_h_factor = clampf((h - 70.0f) * 0.025f, 0.0f, 1.0f);
                    // Authentic Unity shader snow slope formula:
                    float snow_slope = clampf((norm_g - 0.14f) * 6.25f, 0.0f, 1.0f);
                    float ridge_hatch = clampf((s_mtn[0] - 0.12f) * 2.8f, 0.0f, 1.0f);
                    float snow_t = snow_slope * ridge_hatch * mtn_h_factor;

                    // Rock color (0.24, 0.22, 0.23) vs Snow color (0.65, 0.60, 0.60)
                    land_r = land_r * snow_t + 0.24f * (1.0f - snow_t);
                    land_g = land_g * snow_t + 0.22f * (1.0f - snow_t);
                    land_b = land_b * snow_t + 0.23f * (1.0f - snow_t);
                }

                // Apply terrain lighting
                col_r = land_r * lit_r;
                col_g = land_g * lit_g;
                col_b = land_b * lit_b;

                // Coastline edge outline (subtle dark line at water edge)
                float dist_to_water = fabsf(h - 29.5f);
                if (dist_to_water < 1.2f) {
                    float edge_t = 1.0f - (dist_to_water / 1.2f);
                    col_r = col_r * (1.0f - edge_t * 0.45f) + 0.15f * edge_t * 0.45f;
                    col_g = col_g * (1.0f - edge_t * 0.45f) + 0.14f * edge_t * 0.45f;
                    col_b = col_b * (1.0f - edge_t * 0.45f) + 0.12f * edge_t * 0.45f;
                }
            }

            // 3. Forest canopy layer
            if (mask_r > 0.0f) {
                float s_for[4];
                sample_tex_bilinear(forest_tex, 512, 512, 4, u * 150.0f, v * 150.0f, s_for);

                float t_tint_r, t_tint_g, t_tint_b;
                if (biome == 16) { // Plains: warm golden-ochre savanna foliage
                    t_tint_r = 0.88f;
                    t_tint_g = 0.82f;
                    t_tint_b = 0.52f;
                } else { // Meadows & Black Forest: rich olive-moss
                    float tree_lum = (s_for[0] + s_for[1] + s_for[2]) * (1.0f / 3.0f);
                    t_tint_r = 0.78f * (0.80f + 0.30f * tree_lum);
                    t_tint_g = 0.85f * (0.80f + 0.30f * tree_lum);
                    t_tint_b = 0.52f * (0.80f + 0.30f * tree_lum);
                }

                float fr = s_for[0] * t_tint_r;
                float fg = s_for[1] * t_tint_g;
                float fb = s_for[2] * t_tint_b;

                float lit_fr = fr * (0.75f + 0.25f * lit_r);
                float lit_fg = fg * (0.75f + 0.25f * lit_g);
                float lit_fb = fb * (0.75f + 0.25f * lit_b);

                float forest_alpha = mask_r * s_for[3] * 0.88f;
                col_r = col_r * (1.0f - forest_alpha) + lit_fr * forest_alpha;
                col_g = col_g * (1.0f - forest_alpha) + lit_fg * forest_alpha;
                col_b = col_b * (1.0f - forest_alpha) + lit_fb * forest_alpha;
            }

            // 4. Mistlands clouds layer
            if (mask_g > 0.0f) {
                float s_c1[4], s_c2[4];
                sample_tex_bilinear(cloud_tex, 1024, 1024, 4, u * 15.0f, v * 15.0f, s_c1);
                sample_tex_bilinear(cloud_tex, 1024, 1024, 4, u * 20.0f, v * 20.0f, s_c2);

                float c1_alpha = mask_g * s_c1[3];
                float c2_alpha = mask_g * s_c2[3];

                col_r = col_r * (1.0f - c1_alpha) + s_c1[0] * 0.70f * c1_alpha;
                col_g = col_g * (1.0f - c1_alpha) + s_c1[1] * 0.50f * c1_alpha;
                col_b = col_b * (1.0f - c1_alpha) + s_c1[2] * 1.00f * c1_alpha;

                col_r = col_r * (1.0f - c2_alpha) + s_c2[0] * 1.20f * c2_alpha;
                col_g = col_g * (1.0f - c2_alpha) + s_c2[1] * 0.70f * c2_alpha;
                col_b = col_b * (1.0f - c2_alpha) + s_c2[2] * 0.70f * c2_alpha;
            }

            // 5. Outer space / Cosmic abyss boundary at radius 10080m (u,v dist > 0.42)
            float rel_u = u - 0.5f;
            float rel_v = v - 0.5f;
            float uv_dist = sqrtf(rel_u * rel_u + rel_v * rel_v);
            if (uv_dist > 0.418f) {
                float edge_t = clampf((uv_dist - 0.418f) * 90.0f, 0.0f, 1.0f);
                edge_t = edge_t * edge_t * (3.0f - 2.0f * edge_t);

                float s_space[3];
                sample_tex_bilinear(space_tex, 1024, 1024, 3, rel_u * 0.7f + 0.5f, rel_v * 0.7f + 0.5f, s_space);

                col_r = col_r * (1.0f - edge_t) + s_space[0] * edge_t;
                col_g = col_g * (1.0f - edge_t) + s_space[1] * edge_t;
                col_b = col_b * (1.0f - edge_t) + s_space[2] * edge_t;
            }

            // Write output RGB (px = tx, py = 1023 - tz)
            int px = tx;
            int py = N - 1 - tz;
            int out_idx = (py * N + px) * 3;

            out_rgb[out_idx + 0] = (uint8_t)clampf(col_r * 255.0f, 0.0f, 255.0f);
            out_rgb[out_idx + 1] = (uint8_t)clampf(col_g * 255.0f, 0.0f, 255.0f);
            out_rgb[out_idx + 2] = (uint8_t)clampf(col_b * 255.0f, 0.0f, 255.0f);

            // 6. Global telemetry grid (64x64 per tile)
            if ((tx & 15) == 8 && (tz & 15) == 8) {
                int sx = tx >> 4;
                int sy = (N - 1 - tz) >> 4;
                int t_off = (sy * 64 + sx) * 4;
                out_telem[t_off + 0] = map_biome_code(biome);
                int f_int = (int)roundf(clampf(forest, 0.0f, 2.55f) * 100.0f);
                out_telem[t_off + 1] = (uint8_t)clampf((float)f_int, 0.0f, 255.0f);
                int16_t h_dm = (int16_t)roundf(clampf(h, -500.0f, 3000.0f) * 10.0f);
                *(int16_t *)(out_telem + t_off + 2) = h_dm;
            }
        }
    }
}
