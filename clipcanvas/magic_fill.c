/*
 * Fast multi-scale temporally-coherent PatchMatch inpainting for ClipCanvas.
 *
 * Processes a cropped ROI around a stationary watermark region frame-by-frame
 * with zero per-frame heap allocations, outputting a feathered RGBA patch for
 * FFmpeg overlay compositing. On stationary frames it locks onto the prior
 * frame's nearest-neighbor field for flicker-free live texture; on panning or
 * moving-edge frames it runs coarse-to-fine PatchMatch seeded with motion-
 * compensated temporal priors.
 */

#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#define MF_EXPORT __declspec(dllexport)
#else
#define MF_EXPORT
#endif

#define MAX_LEVELS 8

typedef struct {
    int w;
    int h;
    int min_x;
    int min_y;
    int max_x;
    int max_y;
    int valid_count;
    float *rgb;       /* 3 * w * h */
    uint8_t *mask;    /* w * h: 1 = hole, 0 = known */
    uint8_t *valid;   /* w * h: 1 = entire patch around pixel is outside hole */
    int16_t *valid_x; /* valid_count */
    int16_t *valid_y; /* valid_count */
    int16_t *nnx;     /* w * h */
    int16_t *nny;     /* w * h */
    float *nnd;       /* w * h */
    float *acc_r;     /* w * h */
    float *acc_g;     /* w * h */
    float *acc_b;     /* w * h */
    float *acc_w;     /* w * h */
} Level;

typedef struct {
    int roi_w;
    int roi_h;
    int bx;
    int by;
    int bw;
    int bh;
    int feather;
    int touch_flags; /* bit 0=left, 1=top, 2=right, 3=bottom */
    int num_levels;
    int frame_index;
    uint32_t rng;
    Level levels[MAX_LEVELS];
    float *prev_rgb;      /* 3 * roi_w * roi_h (repaired previous frame) */
    uint8_t *prev_src;    /* 3 * roi_w * roi_h (raw previous frame border) */
    int16_t *prev_nnx;    /* roi_w * roi_h */
    int16_t *prev_nny;    /* roi_w * roi_h */
    uint8_t *alpha_mask;  /* bw * bh */
    float pweights_3[49]; /* half=3 (7x7) */
    float pweights_4[81]; /* half=4 (9x9) */
} MagicCtx;

static inline float xrand(uint32_t *state) {
    uint32_t x = *state;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    *state = x;
    return (float)(x & 0x00ffffffu) * (1.0f / 16777216.0f);
}

static inline int clamp_i(int v, int lo, int hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

static void init_weights(float *out, int half) {
    int side = half * 2 + 1;
    float sigma = (float)half * 0.7f;
    float denom = 2.0f * sigma * sigma;
    for (int dy = -half; dy <= half; dy++) {
        for (int dx = -half; dx <= half; dx++) {
            out[(dy + half) * side + (dx + half)] = expf(-(float)(dx * dx + dy * dy) / denom);
        }
    }
}

static void build_valid_sources(Level *lvl, int half) {
    int W = lvl->w;
    int H = lvl->h;
    memset(lvl->valid, 0, (size_t)W * (size_t)H);
    int cnt = 0;
    for (int y = half; y < H - half; y++) {
        for (int x = half; x < W - half; x++) {
            int ok = 1;
            for (int dy = -half; dy <= half && ok; dy++) {
                const uint8_t *mrow = lvl->mask + (size_t)(y + dy) * W;
                for (int dx = -half; dx <= half; dx++) {
                    if (mrow[x + dx]) {
                        ok = 0;
                        break;
                    }
                }
            }
            if (ok) {
                lvl->valid[y * W + x] = 1;
                lvl->valid_x[cnt] = (int16_t)x;
                lvl->valid_y[cnt] = (int16_t)y;
                cnt++;
            }
        }
    }
    lvl->valid_count = cnt;
}

static void compute_hole_bounds(Level *lvl) {
    int W = lvl->w, H = lvl->h;
    int min_x = W, min_y = H, max_x = -1, max_y = -1;
    for (int y = 0; y < H; y++) {
        const uint8_t *row = lvl->mask + (size_t)y * W;
        for (int x = 0; x < W; x++) {
            if (row[x]) {
                if (x < min_x) min_x = x;
                if (y < min_y) min_y = y;
                if (x > max_x) max_x = x;
                if (y > max_y) max_y = y;
            }
        }
    }
    lvl->min_x = min_x;
    lvl->min_y = min_y;
    lvl->max_x = max_x;
    lvl->max_y = max_y;
}

static int alloc_level(Level *lvl, int w, int h) {
    memset(lvl, 0, sizeof(*lvl));
    lvl->w = w;
    lvl->h = h;
    size_t n = (size_t)w * (size_t)h;
    lvl->rgb = (float *)calloc(n * 3, sizeof(float));
    lvl->mask = (uint8_t *)calloc(n, sizeof(uint8_t));
    lvl->valid = (uint8_t *)calloc(n, sizeof(uint8_t));
    lvl->valid_x = (int16_t *)malloc(n * sizeof(int16_t));
    lvl->valid_y = (int16_t *)malloc(n * sizeof(int16_t));
    lvl->nnx = (int16_t *)calloc(n, sizeof(int16_t));
    lvl->nny = (int16_t *)calloc(n, sizeof(int16_t));
    lvl->nnd = (float *)malloc(n * sizeof(float));
    lvl->acc_r = (float *)malloc(n * sizeof(float));
    lvl->acc_g = (float *)malloc(n * sizeof(float));
    lvl->acc_b = (float *)malloc(n * sizeof(float));
    lvl->acc_w = (float *)malloc(n * sizeof(float));
    return (lvl->rgb && lvl->mask && lvl->valid && lvl->valid_x && lvl->valid_y &&
            lvl->nnx && lvl->nny && lvl->nnd && lvl->acc_r && lvl->acc_g &&
            lvl->acc_b && lvl->acc_w);
}

static void free_level(Level *lvl) {
    free(lvl->rgb);
    free(lvl->mask);
    free(lvl->valid);
    free(lvl->valid_x);
    free(lvl->valid_y);
    free(lvl->nnx);
    free(lvl->nny);
    free(lvl->nnd);
    free(lvl->acc_r);
    free(lvl->acc_g);
    free(lvl->acc_b);
    free(lvl->acc_w);
    memset(lvl, 0, sizeof(*lvl));
}

MF_EXPORT void mf_destroy(void *handle) {
    MagicCtx *ctx = (MagicCtx *)handle;
    if (!ctx) return;
    for (int i = 0; i < ctx->num_levels; i++) {
        free_level(&ctx->levels[i]);
    }
    free(ctx->prev_rgb);
    free(ctx->prev_src);
    free(ctx->prev_nnx);
    free(ctx->prev_nny);
    free(ctx->alpha_mask);
    free(ctx);
}

MF_EXPORT void *mf_create(int roi_w, int roi_h, int bx, int by, int bw, int bh, int feather, int touch_flags) {
    if (roi_w < 8 || roi_h < 8 || bw <= 0 || bh <= 0) return NULL;
    MagicCtx *ctx = (MagicCtx *)calloc(1, sizeof(MagicCtx));
    if (!ctx) return NULL;

    ctx->roi_w = roi_w;
    ctx->roi_h = roi_h;
    ctx->bx = bx;
    ctx->by = by;
    ctx->bw = bw;
    ctx->bh = bh;
    ctx->feather = feather < 0 ? 0 : feather;
    ctx->touch_flags = touch_flags;
    ctx->rng = 0x9e3779b9u ^ (uint32_t)(roi_w * 73856093) ^ (uint32_t)(roi_h * 19349663);

    init_weights(ctx->pweights_3, 3);
    init_weights(ctx->pweights_4, 4);

    /* Level 0: full resolution ROI (7x7 patches at full-res give crisp grain
     * and ~2x faster per-frame baking than 9x9). */
    if (!alloc_level(&ctx->levels[0], roi_w, roi_h)) {
        mf_destroy(ctx);
        return NULL;
    }
    for (int y = by; y < by + bh; y++) {
        if (y < 0 || y >= roi_h) continue;
        uint8_t *row = ctx->levels[0].mask + (size_t)y * roi_w;
        for (int x = bx; x < bx + bw; x++) {
            if (x >= 0 && x < roi_w) row[x] = 1;
        }
    }
    compute_hole_bounds(&ctx->levels[0]);
    build_valid_sources(&ctx->levels[0], 3);
    ctx->num_levels = 1;

    /* Build pyramid until hole side <= 16px */
    int hole_dim = bw > bh ? bw : bh;
    while (hole_dim > 16 && ctx->num_levels < MAX_LEVELS) {
        Level *prev = &ctx->levels[ctx->num_levels - 1];
        if (prev->w < 32 || prev->h < 32) break;
        int nw = prev->w / 2;
        int nh = prev->h / 2;
        Level *cur = &ctx->levels[ctx->num_levels];
        if (!alloc_level(cur, nw, nh)) {
            mf_destroy(ctx);
            return NULL;
        }
        for (int y = 0; y < nh; y++) {
            for (int x = 0; x < nw; x++) {
                int valid_cnt = 0;
                for (int dy = 0; dy < 2; dy++) {
                    int sy = clamp_i(y * 2 + dy, 0, prev->h - 1);
                    for (int dx = 0; dx < 2; dx++) {
                        int sx = clamp_i(x * 2 + dx, 0, prev->w - 1);
                        if (!prev->mask[sy * prev->w + sx]) valid_cnt++;
                    }
                }
                cur->mask[y * nw + x] = (valid_cnt == 0) ? 1 : 0;
            }
        }
        compute_hole_bounds(cur);
        build_valid_sources(cur, 3);
        ctx->num_levels++;
        hole_dim = (hole_dim + 1) / 2;
    }

    size_t n0 = (size_t)roi_w * (size_t)roi_h;
    ctx->prev_rgb = (float *)calloc(n0 * 3, sizeof(float));
    ctx->prev_src = (uint8_t *)calloc(n0 * 3, sizeof(uint8_t));
    ctx->prev_nnx = (int16_t *)calloc(n0, sizeof(int16_t));
    ctx->prev_nny = (int16_t *)calloc(n0, sizeof(int16_t));
    ctx->alpha_mask = (uint8_t *)malloc((size_t)bw * (size_t)bh);
    if (!ctx->prev_rgb || !ctx->prev_src || !ctx->prev_nnx || !ctx->prev_nny || !ctx->alpha_mask) {
        mf_destroy(ctx);
        return NULL;
    }

    /* Precompute smoothstep inside-edge feather mask; frame borders stay opaque. */
    int min_side = bw < bh ? bw : bh;
    int eff_f = ctx->feather < (min_side / 2) ? ctx->feather : (min_side / 2);
    int touch_l = (touch_flags & 1) != 0;
    int touch_t = (touch_flags & 2) != 0;
    int touch_r = (touch_flags & 4) != 0;
    int touch_b = (touch_flags & 8) != 0;
    for (int v = 0; v < bh; v++) {
        int dvt = touch_t ? 9999 : v;
        int dvb = touch_b ? 9999 : (bh - 1 - v);
        int dv = dvt < dvb ? dvt : dvb;
        for (int u = 0; u < bw; u++) {
            uint8_t a = 255;
            if (eff_f > 0) {
                int dul = touch_l ? 9999 : u;
                int dur = touch_r ? 9999 : (bw - 1 - u);
                int du = dul < dur ? dul : dur;
                int ed = du < dv ? du : dv;
                if (ed < eff_f) {
                    float t = (float)(ed + 1) / (float)(eff_f + 1);
                    a = (uint8_t)lroundf(255.0f * t * t * (3.0f - 2.0f * t));
                }
            }
            ctx->alpha_mask[v * bw + u] = a;
        }
    }

    return ctx;
}

static void downsample_rgb(const Level *src, Level *dst) {
    int W = src->w, H = src->h;
    int nw = dst->w, nh = dst->h;
    for (int y = 0; y < nh; y++) {
        for (int x = 0; x < nw; x++) {
            float vr = 0, vg = 0, vb = 0, mr = 0, mg = 0, mb = 0;
            int vcnt = 0, acnt = 0;
            for (int dy = 0; dy < 2; dy++) {
                int sy = clamp_i(y * 2 + dy, 0, H - 1);
                for (int dx = 0; dx < 2; dx++) {
                    int sx = clamp_i(x * 2 + dx, 0, W - 1);
                    int k = sy * W + sx;
                    const float *p = src->rgb + (size_t)k * 3;
                    mr += p[0]; mg += p[1]; mb += p[2]; acnt++;
                    if (!src->mask[k]) {
                        vr += p[0]; vg += p[1]; vb += p[2]; vcnt++;
                    }
                }
            }
            float *d = dst->rgb + (size_t)(y * nw + x) * 3;
            if (vcnt > 0) {
                float inv = 1.0f / (float)vcnt;
                d[0] = vr * inv; d[1] = vg * inv; d[2] = vb * inv;
            } else {
                float inv = 1.0f / (float)acnt;
                d[0] = mr * inv; d[1] = mg * inv; d[2] = mb * inv;
            }
        }
    }
}

static void diffuse_hole(Level *lvl, int iterations) {
    int W = lvl->w, H = lvl->h;
    if (lvl->max_x < lvl->min_x) return;
    for (int it = 0; it < iterations; it++) {
        for (int y = lvl->min_y; y <= lvl->max_y; y++) {
            int row = y * W;
            for (int x = lvl->min_x; x <= lvl->max_x; x++) {
                int k = row + x;
                if (!lvl->mask[k]) continue;
                float r = 0, g = 0, b = 0;
                int n = 0;
                if (x > 0)     { const float *p = lvl->rgb + (size_t)(k - 1) * 3; r += p[0]; g += p[1]; b += p[2]; n++; }
                if (x < W - 1) { const float *p = lvl->rgb + (size_t)(k + 1) * 3; r += p[0]; g += p[1]; b += p[2]; n++; }
                if (y > 0)     { const float *p = lvl->rgb + (size_t)(k - W) * 3; r += p[0]; g += p[1]; b += p[2]; n++; }
                if (y < H - 1) { const float *p = lvl->rgb + (size_t)(k + W) * 3; r += p[0]; g += p[1]; b += p[2]; n++; }
                if (n > 0) {
                    float inv = 1.0f / (float)n;
                    float *d = lvl->rgb + (size_t)k * 3;
                    d[0] = r * inv; d[1] = g * inv; d[2] = b * inv;
                }
            }
        }
    }
}

static void upsample_hole(const Level *coarse, Level *fine) {
    int pw = coarse->w, ph = coarse->h;
    int cw = fine->w;
    if (fine->max_x < fine->min_x) return;
    for (int y = fine->min_y; y <= fine->max_y; y++) {
        float sy = (float)y * 0.5f;
        if (sy > (float)(ph - 1)) sy = (float)(ph - 1);
        int yA = (int)sy;
        int yB = yA + 1 < ph ? yA + 1 : ph - 1;
        float fy = sy - (float)yA;
        int row = y * cw;
        for (int x = fine->min_x; x <= fine->max_x; x++) {
            int k = row + x;
            if (!fine->mask[k]) continue;
            float sx = (float)x * 0.5f;
            if (sx > (float)(pw - 1)) sx = (float)(pw - 1);
            int xA = (int)sx;
            int xB = xA + 1 < pw ? xA + 1 : pw - 1;
            float fx = sx - (float)xA;
            const float *p00 = coarse->rgb + (size_t)(yA * pw + xA) * 3;
            const float *p10 = coarse->rgb + (size_t)(yA * pw + xB) * 3;
            const float *p01 = coarse->rgb + (size_t)(yB * pw + xA) * 3;
            const float *p11 = coarse->rgb + (size_t)(yB * pw + xB) * 3;
            float w00 = (1.0f - fx) * (1.0f - fy);
            float w10 = fx * (1.0f - fy);
            float w01 = (1.0f - fx) * fy;
            float w11 = fx * fy;
            float *d = fine->rgb + (size_t)k * 3;
            d[0] = p00[0] * w00 + p10[0] * w10 + p01[0] * w01 + p11[0] * w11;
            d[1] = p00[1] * w00 + p10[1] * w10 + p01[1] * w01 + p11[1] * w11;
            d[2] = p00[2] * w00 + p10[2] * w10 + p01[2] * w01 + p11[2] * w11;
        }
    }
}

static inline float patch_dist(
    const Level *lvl, const float *pw, int half,
    int tx, int ty, int sx, int sy,
    const float *prev_rgb, int mvx, int mvy, float temporal_w,
    int prev_sx, int prev_sy, float offset_lock_w
) {
    int W = lvl->w, H = lvl->h;
    int side = half * 2 + 1;
    const float *rgb = lvl->rgb;
    const uint8_t *mask = lvl->mask;
    float sum = 0.0f;

    for (int dy = -half; dy <= half; dy++) {
        int trow = (ty + dy) * W;
        int srow = (sy + dy) * W;
        const float *wrow = pw + (dy + half) * side + half;
        int py_prev = ty + dy - mvy;
        int prev_row_ok = (prev_rgb != NULL && temporal_w > 0.0f && py_prev >= 0 && py_prev < H);
        int prow = py_prev * W;
        for (int dx = -half; dx <= half; dx++) {
            int tk = trow + tx + dx;
            int sk = srow + sx + dx;
            const float *tp = rgb + (size_t)tk * 3;
            const float *sp = rgb + (size_t)sk * 3;
            float dr = tp[0] - sp[0];
            float dg = tp[1] - sp[1];
            float db = tp[2] - sp[2];
            float mw = mask[tk] ? 1.0f : 3.0f;
            float w = wrow[dx];
            sum += (dr * dr + dg * dg + db * db) * w * mw;
            if (prev_row_ok && mask[tk]) {
                int px_prev = tx + dx - mvx;
                if (px_prev >= 0 && px_prev < W) {
                    const float *pp = prev_rgb + (size_t)(prow + px_prev) * 3;
                    float tr = sp[0] - pp[0];
                    float tg = sp[1] - pp[1];
                    float tb = sp[2] - pp[2];
                    sum += (tr * tr + tg * tg + tb * tb) * w * temporal_w;
                }
            }
        }
    }

    float dx_d = (float)(sx - tx);
    float dy_d = (float)(sy - ty);
    sum += sqrtf(dx_d * dx_d + dy_d * dy_d) * 3.0f;

    if (offset_lock_w > 0.0f && prev_sx >= 0) {
        int jx = sx - prev_sx;
        int jy = sy - prev_sy;
        if (jx != 0 || jy != 0) {
            sum += offset_lock_w * (1.0f + 0.15f * sqrtf((float)(jx * jx + jy * jy)));
        }
    }
    return sum;
}

static void solve_level(
    MagicCtx *ctx, Level *lvl, int half,
    int em_iters, int pm_iters, int final_sharp,
    int seed_from_prev, int mvx, int mvy, float temporal_w, float offset_lock_w
) {
    int W = lvl->w, H = lvl->h;
    if (lvl->max_x < lvl->min_x) return;
    if (lvl->valid_count <= 0 || W < half * 2 + 1 || H < half * 2 + 1) {
        diffuse_hole(lvl, 60);
        return;
    }

    const float *pw = (half == 4) ? ctx->pweights_4 : ctx->pweights_3;
    int t_min_x = clamp_i(lvl->min_x - half, half, W - 1 - half);
    int t_min_y = clamp_i(lvl->min_y - half, half, H - 1 - half);
    int t_max_x = clamp_i(lvl->max_x + half, half, W - 1 - half);
    int t_max_y = clamp_i(lvl->max_y + half, half, H - 1 - half);
    int side = half * 2 + 1;

    const float *prev_rgb = seed_from_prev ? ctx->prev_rgb : NULL;

    /* Initialize NNF (motion-compensated previous frame seed when available). */
    for (int y = t_min_y; y <= t_max_y; y++) {
        int row = y * W;
        for (int x = t_min_x; x <= t_max_x; x++) {
            int k = row + x;
            int seeded = 0;
            if (seed_from_prev) {
                int py = y - mvy;
                int px = x - mvx;
                if (px >= half && px < W - half && py >= half && py < H - half) {
                    int pk = py * W + px;
                    int sx = ctx->prev_nnx[pk] + mvx;
                    int sy = ctx->prev_nny[pk] + mvy;
                    if (sx >= half && sx < W - half && sy >= half && sy < H - half &&
                        lvl->valid[sy * W + sx]) {
                        lvl->nnx[k] = (int16_t)sx;
                        lvl->nny[k] = (int16_t)sy;
                        seeded = 1;
                    }
                }
            }
            if (!seeded) {
                int pick = (int)(xrand(&ctx->rng) * (float)lvl->valid_count);
                if (pick >= lvl->valid_count) pick = lvl->valid_count - 1;
                lvl->nnx[k] = lvl->valid_x[pick];
                lvl->nny[k] = lvl->valid_y[pick];
            }
        }
    }

    size_t n = (size_t)W * (size_t)H;
    for (int em = 0; em < em_iters; em++) {
        for (int y = t_min_y; y <= t_max_y; y++) {
            int row = y * W;
            for (int x = t_min_x; x <= t_max_x; x++) {
                int k = row + x;
                int psx = -1, psy = -1;
                if (seed_from_prev && offset_lock_w > 0.0f) {
                    int py = y - mvy, px = x - mvx;
                    if (px >= half && px < W - half && py >= half && py < H - half) {
                        int pk = py * W + px;
                        psx = ctx->prev_nnx[pk] + mvx;
                        psy = ctx->prev_nny[pk] + mvy;
                    }
                }
                lvl->nnd[k] = patch_dist(
                    lvl, pw, half, x, y, lvl->nnx[k], lvl->nny[k],
                    prev_rgb, mvx, mvy, temporal_w, psx, psy, offset_lock_w
                );
            }
        }

        for (int pm = 0; pm < pm_iters; pm++) {
            int rev = (pm & 1) != 0;
            int y_start = rev ? t_max_y : t_min_y;
            int y_end   = rev ? t_min_y - 1 : t_max_y + 1;
            int y_step  = rev ? -1 : 1;
            int x_start = rev ? t_max_x : t_min_x;
            int x_end   = rev ? t_min_x - 1 : t_max_x + 1;
            int x_step  = rev ? -1 : 1;

            for (int y = y_start; y != y_end; y += y_step) {
                int row = y * W;
                for (int x = x_start; x != x_end; x += x_step) {
                    int k = row + x;
                    int bx = lvl->nnx[k];
                    int by = lvl->nny[k];
                    float bd = lvl->nnd[k];

                    int psx = -1, psy = -1;
                    if (seed_from_prev && offset_lock_w > 0.0f) {
                        int py = y - mvy, px = x - mvx;
                        if (px >= half && px < W - half && py >= half && py < H - half) {
                            int pk = py * W + px;
                            psx = ctx->prev_nnx[pk] + mvx;
                            psy = ctx->prev_nny[pk] + mvy;
                        }
                    }

                    int nx = x - x_step;
                    if (nx >= t_min_x && nx <= t_max_x) {
                        int nk = row + nx;
                        int cx = lvl->nnx[nk] + x_step;
                        int cy = lvl->nny[nk];
                        if (cx >= half && cx < W - half && cy >= half && cy < H - half &&
                            lvl->valid[cy * W + cx]) {
                            float d = patch_dist(lvl, pw, half, x, y, cx, cy,
                                                 prev_rgb, mvx, mvy, temporal_w, psx, psy, offset_lock_w);
                            if (d < bd) { bd = d; bx = cx; by = cy; }
                        }
                    }

                    int ny = y - y_step;
                    if (ny >= t_min_y && ny <= t_max_y) {
                        int nk = ny * W + x;
                        int cx = lvl->nnx[nk];
                        int cy = lvl->nny[nk] + y_step;
                        if (cx >= half && cx < W - half && cy >= half && cy < H - half &&
                            lvl->valid[cy * W + cx]) {
                            float d = patch_dist(lvl, pw, half, x, y, cx, cy,
                                                 prev_rgb, mvx, mvy, temporal_w, psx, psy, offset_lock_w);
                            if (d < bd) { bd = d; bx = cx; by = cy; }
                        }
                    }

                    float radius = (float)(W > H ? W : H) * (offset_lock_w > 0.0f ? 0.25f : 0.45f);
                    while (radius >= 1.0f) {
                        int cx = bx + (int)lroundf((xrand(&ctx->rng) * 2.0f - 1.0f) * radius);
                        int cy = by + (int)lroundf((xrand(&ctx->rng) * 2.0f - 1.0f) * radius);
                        if (cx >= half && cx < W - half && cy >= half && cy < H - half &&
                            lvl->valid[cy * W + cx]) {
                            float d = patch_dist(lvl, pw, half, x, y, cx, cy,
                                                 prev_rgb, mvx, mvy, temporal_w, psx, psy, offset_lock_w);
                            if (d < bd) { bd = d; bx = cx; by = cy; }
                        }
                        radius *= 0.5f;
                    }

                    lvl->nnx[k] = (int16_t)bx;
                    lvl->nny[k] = (int16_t)by;
                    lvl->nnd[k] = bd;
                }
            }
        }

        memset(lvl->acc_r, 0, n * sizeof(float));
        memset(lvl->acc_g, 0, n * sizeof(float));
        memset(lvl->acc_b, 0, n * sizeof(float));
        memset(lvl->acc_w, 0, n * sizeof(float));

        int is_sharp = final_sharp && (em == em_iters - 1);
        for (int y = t_min_y; y <= t_max_y; y++) {
            int row = y * W;
            for (int x = t_min_x; x <= t_max_x; x++) {
                int k = row + x;
                int sx = lvl->nnx[k];
                int sy = lvl->nny[k];
                if (is_sharp) {
                    int edge_near = (x == t_min_x || x == t_max_x || y == t_min_y || y == t_max_y);
                    int r_span = edge_near ? half : 1;
                    float sim = 1.0f / (1.0f + lvl->nnd[k] * 0.002f);
                    for (int dy = -r_span; dy <= r_span; dy++) {
                        int trow = (y + dy) * W;
                        int srow = (sy + dy) * W;
                        for (int dx = -r_span; dx <= r_span; dx++) {
                            int tk = trow + x + dx;
                            if (!lvl->mask[tk]) continue;
                            float w = ((dx == 0 && dy == 0) ? 4.0f : 1.0f) * sim;
                            const float *sp = lvl->rgb + (size_t)(srow + sx + dx) * 3;
                            lvl->acc_r[tk] += sp[0] * w;
                            lvl->acc_g[tk] += sp[1] * w;
                            lvl->acc_b[tk] += sp[2] * w;
                            lvl->acc_w[tk] += w;
                        }
                    }
                } else {
                    float sim = 1.0f / (1.0f + lvl->nnd[k] * 0.0008f);
                    for (int dy = -half; dy <= half; dy++) {
                        int trow = (y + dy) * W;
                        int srow = (sy + dy) * W;
                        const float *wrow = pw + (dy + half) * side + half;
                        for (int dx = -half; dx <= half; dx++) {
                            int tk = trow + x + dx;
                            if (!lvl->mask[tk]) continue;
                            float w = sim * wrow[dx];
                            const float *sp = lvl->rgb + (size_t)(srow + sx + dx) * 3;
                            lvl->acc_r[tk] += sp[0] * w;
                            lvl->acc_g[tk] += sp[1] * w;
                            lvl->acc_b[tk] += sp[2] * w;
                            lvl->acc_w[tk] += w;
                        }
                    }
                }
            }
        }

        for (int y = lvl->min_y; y <= lvl->max_y; y++) {
            int row = y * W;
            for (int x = lvl->min_x; x <= lvl->max_x; x++) {
                int k = row + x;
                if (!lvl->mask[k] || lvl->acc_w[k] <= 0.0f) continue;
                float inv = 1.0f / lvl->acc_w[k];
                float *dp = lvl->rgb + (size_t)k * 3;
                dp[0] = lvl->acc_r[k] * inv;
                dp[1] = lvl->acc_g[k] * inv;
                dp[2] = lvl->acc_b[k] * inv;
            }
        }
    }
}

/* Estimate border motion and dominant 2D translation around the watermark box. */
static float estimate_border_motion(
    const MagicCtx *ctx, const uint8_t *cur_rgb, int *out_mvx, int *out_mvy
) {
    int W = ctx->roi_w, H = ctx->roi_h;
    const uint8_t *prev = ctx->prev_src;
    const uint8_t *mask = ctx->levels[0].mask;

    int x0 = clamp_i(ctx->bx - 24, 12, W - 13);
    int y0 = clamp_i(ctx->by - 24, 12, H - 13);
    int x1 = clamp_i(ctx->bx + ctx->bw + 24, 12, W - 13);
    int y1 = clamp_i(ctx->by + ctx->bh + 24, 12, H - 13);

    float zero_err = 0.0f;
    int zero_cnt = 0;
    for (int y = y0; y <= y1; y += 2) {
        int row = y * W;
        for (int x = x0; x <= x1; x += 2) {
            int k = row + x;
            if (mask[k]) continue;
            const uint8_t *a = cur_rgb + (size_t)k * 3;
            const uint8_t *b = prev + (size_t)k * 3;
            zero_err += (float)(abs((int)a[0] - (int)b[0]) +
                                abs((int)a[1] - (int)b[1]) +
                                abs((int)a[2] - (int)b[2]));
            zero_cnt++;
        }
    }
    float mad = zero_cnt > 0 ? zero_err / (float)(zero_cnt * 3) : 0.0f;
    *out_mvx = 0;
    *out_mvy = 0;
    if (mad < 2.0f) return mad;

    /* Coarse-to-fine translation search in [-12..12] on the border ring. */
    float best_err = mad;
    int best_dx = 0, best_dy = 0;
    for (int dy = -12; dy <= 12; dy += 3) {
        for (int dx = -12; dx <= 12; dx += 3) {
            if (dx == 0 && dy == 0) continue;
            float err = 0.0f;
            int cnt = 0;
            for (int y = y0; y <= y1; y += 3) {
                int py = y - dy;
                if (py < 0 || py >= H) continue;
                int row = y * W, prow = py * W;
                for (int x = x0; x <= x1; x += 3) {
                    int k = row + x;
                    if (mask[k]) continue;
                    int px = x - dx;
                    if (px < 0 || px >= W || mask[prow + px]) continue;
                    const uint8_t *a = cur_rgb + (size_t)k * 3;
                    const uint8_t *b = prev + (size_t)(prow + px) * 3;
                    err += (float)(abs((int)a[0] - (int)b[0]) +
                                   abs((int)a[1] - (int)b[1]) +
                                   abs((int)a[2] - (int)b[2]));
                    cnt++;
                }
            }
            if (cnt > 16) {
                float score = err / (float)(cnt * 3);
                if (score + 0.35f < best_err) {
                    best_err = score;
                    best_dx = dx;
                    best_dy = dy;
                }
            }
        }
    }

    int rx = best_dx, ry = best_dy;
    for (int dy = ry - 2; dy <= ry + 2; dy++) {
        for (int dx = rx - 2; dx <= rx + 2; dx++) {
            float err = 0.0f;
            int cnt = 0;
            for (int y = y0; y <= y1; y += 2) {
                int py = y - dy;
                if (py < 0 || py >= H) continue;
                int row = y * W, prow = py * W;
                for (int x = x0; x <= x1; x += 2) {
                    int k = row + x;
                    if (mask[k]) continue;
                    int px = x - dx;
                    if (px < 0 || px >= W || mask[prow + px]) continue;
                    const uint8_t *a = cur_rgb + (size_t)k * 3;
                    const uint8_t *b = prev + (size_t)(prow + px) * 3;
                    err += (float)(abs((int)a[0] - (int)b[0]) +
                                   abs((int)a[1] - (int)b[1]) +
                                   abs((int)a[2] - (int)b[2]));
                    cnt++;
                }
            }
            if (cnt > 16) {
                float score = err / (float)(cnt * 3);
                if (score < best_err) {
                    best_err = score;
                    best_dx = dx;
                    best_dy = dy;
                }
            }
        }
    }

    *out_mvx = best_dx;
    *out_mvy = best_dy;
    return mad;
}

MF_EXPORT int mf_process_frame(void *handle, const uint8_t *roi_rgb, uint8_t *out_rgba) {
    MagicCtx *ctx = (MagicCtx *)handle;
    if (!ctx || !roi_rgb || !out_rgba) return -1;

    Level *l0 = &ctx->levels[0];
    size_t n0 = (size_t)ctx->roi_w * (size_t)ctx->roi_h;
    for (size_t i = 0; i < n0 * 3; i++) {
        l0->rgb[i] = (float)roi_rgb[i];
    }

    int mvx = 0, mvy = 0;
    float border_mad = 999.0f;
    if (ctx->frame_index > 0) {
        border_mad = estimate_border_motion(ctx, roi_rgb, &mvx, &mvy);
    }

    if (ctx->frame_index > 0 && border_mad < 2.0f && mvx == 0 && mvy == 0) {
        /* Stationary/gentle-grain frame: seed hole from previous repaired pixels +
         * lock NNF strongly to previous frame so live grain updates with zero shimmer. */
        for (int y = l0->min_y; y <= l0->max_y; y++) {
            int row = y * l0->w;
            for (int x = l0->min_x; x <= l0->max_x; x++) {
                int k = row + x;
                if (!l0->mask[k]) continue;
                l0->rgb[k * 3 + 0] = ctx->prev_rgb[k * 3 + 0];
                l0->rgb[k * 3 + 1] = ctx->prev_rgb[k * 3 + 1];
                l0->rgb[k * 3 + 2] = ctx->prev_rgb[k * 3 + 2];
            }
        }
        solve_level(ctx, l0, 3, 2, 2, 1, 1, 0, 0, 0.45f, 3500.0f);
    } else {
        /* Frame 0 or panning/moving-edge frame: full coarse-to-fine pyramid so
         * newly entering edges propagate cleanly, with motion-compensated temporal prior. */
        for (int i = 1; i < ctx->num_levels; i++) {
            downsample_rgb(&ctx->levels[i - 1], &ctx->levels[i]);
        }
        for (int lvl = ctx->num_levels - 1; lvl >= 0; lvl--) {
            Level *cur = &ctx->levels[lvl];
            if (lvl == ctx->num_levels - 1) {
                diffuse_hole(cur, 70);
            } else {
                upsample_hole(&ctx->levels[lvl + 1], cur);
            }
            int half = 3;
            int em_iters = (lvl == 0) ? (ctx->frame_index == 0 ? 3 : 2) : 3;
            int pm_iters = (lvl == 0) ? (ctx->frame_index == 0 ? 3 : 2) : 3;
            int use_prev = (lvl == 0 && ctx->frame_index > 0);
            float tw = use_prev ? (border_mad < 8.0f ? 0.35f : 0.15f) : 0.0f;
            float lock_w = use_prev ? (border_mad < 6.0f ? 800.0f : 150.0f) : 0.0f;
            solve_level(ctx, cur, half, em_iters, pm_iters, lvl == 0,
                        use_prev, mvx, mvy, tw, lock_w);
        }
    }

    /* Save temporal state for next frame */
    memcpy(ctx->prev_rgb, l0->rgb, n0 * 3 * sizeof(float));
    memcpy(ctx->prev_src, roi_rgb, n0 * 3);
    memcpy(ctx->prev_nnx, l0->nnx, n0 * sizeof(int16_t));
    memcpy(ctx->prev_nny, l0->nny, n0 * sizeof(int16_t));
    ctx->frame_index++;

    /* Emit feathered RGBA patch */
    for (int v = 0; v < ctx->bh; v++) {
        int gy = ctx->by + v;
        int row = gy * ctx->roi_w;
        int out_row = v * ctx->bw;
        for (int u = 0; u < ctx->bw; u++) {
            int gx = ctx->bx + u;
            const float *p = l0->rgb + (size_t)(row + gx) * 3;
            uint8_t *d = out_rgba + (size_t)(out_row + u) * 4;
            int r = (int)lroundf(p[0]);
            int g = (int)lroundf(p[1]);
            int b = (int)lroundf(p[2]);
            d[0] = (uint8_t)clamp_i(r, 0, 255);
            d[1] = (uint8_t)clamp_i(g, 0, 255);
            d[2] = (uint8_t)clamp_i(b, 0, 255);
            d[3] = ctx->alpha_mask[out_row + u];
        }
    }
    return 0;
}
