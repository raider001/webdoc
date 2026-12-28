// mipmaps.ts - mip chains for the WebGPU renderer. WebGPU has no generateMipmap(), so each level
// is drawn from the one above it in a small render pass.

import type { GlbMaterial } from './gltf.js';

/* eslint-disable @typescript-eslint/no-explicit-any */
type GpuAny = any;

/**
 * How the model shader reads a map, which decides how its texels may be averaged:
 * - `color` is decoded with pow(2.2), so it is averaged in linear light and encoded again.
 * - `normal` is a unit vector, so it is averaged as a vector and renormalized.
 * - `data` is read as stored (ORM, team/emissive mask), so it is averaged as stored.
 */
export type MapKind = 'data' | 'color' | 'normal';

const KIND_ID: Record<MapKind, number> = { data: 0, color: 1, normal: 2 };

const MIP_WGSL = `
@group(0) @binding(0) var src: texture_2d<f32>;

struct VsOut {
  @builtin(position) pos: vec4<f32>,
  @location(0) @interpolate(flat) kind: u32,
};

// The map kind arrives as the instance index: one pipeline for all three kinds compiles much
// faster than three, and that compile delays the first picture on a page.
@vertex
fn vsMain(@builtin(vertex_index) vid: u32, @builtin(instance_index) kind: u32) -> VsOut {
  return VsOut(vec4<f32>(f32(vid & 1u) * 4.0 - 1.0, f32(vid >> 1u) * 4.0 - 1.0, 0.0, 1.0), kind);
}

// Weights of source texels 2i, 2i + 1 and 2i + 2 in destination texel i, on an axis n texels long.
// An odd n does not halve evenly, so there each destination texel covers a little more than two.
fn boxWeights(i: u32, n: u32) -> vec3<f32> {
  if (n == 1u) { return vec3<f32>(1.0, 0.0, 0.0); }
  if (n % 2u == 0u) { return vec3<f32>(0.5, 0.5, 0.0); }
  let h = n / 2u;
  return vec3<f32>(f32(h - i), f32(h), f32(i + 1u)) / f32(n);
}

fn decode(c: vec4<f32>, kind: u32) -> vec4<f32> {
  if (kind == ${KIND_ID.color}u) { return vec4<f32>(pow(c.rgb, vec3<f32>(2.2)), c.a); }
  if (kind == ${KIND_ID.normal}u) { return vec4<f32>(c.rgb * 2.0 - 1.0, c.a); }
  return c;
}

fn encode(c: vec4<f32>, kind: u32) -> vec4<f32> {
  if (kind == ${KIND_ID.color}u) { return vec4<f32>(pow(c.rgb, vec3<f32>(1.0 / 2.2)), c.a); }
  if (kind == ${KIND_ID.normal}u) {
    // Opposing normals can cancel out; flat is the neutral answer then.
    let len = length(c.rgb);
    let n = select(vec3<f32>(0.0, 0.0, 1.0), c.rgb / max(len, 1e-4), len > 1e-4);
    return vec4<f32>(n * 0.5 + 0.5, c.a);
  }
  return c;
}

@fragment
fn fsMain(in: VsOut) -> @location(0) vec4<f32> {
  let dst = vec2<u32>(in.pos.xy);
  let size = textureDimensions(src);
  let wx = boxWeights(dst.x, size.x);
  let wy = boxWeights(dst.y, size.y);
  var sum = vec4<f32>(0.0);
  for (var y = 0u; y < 3u; y++) {
    for (var x = 0u; x < 3u; x++) {
      let w = wx[x] * wy[y];
      if (w > 0.0) { sum += decode(textureLoad(src, dst * 2u + vec2<u32>(x, y), 0), in.kind) * w; }
    }
  }
  return encode(sum, in.kind);
}
`;

/** Levels in a full chain, from width x height down to 1x1. */
export function mipLevelCount(width: number, height: number): number {
  return 32 - Math.clz32(Math.max(width, height));
}

/**
 * The kind of each glTF texture, from the material slots that use it. A texture read in two
 * different ways cannot suit both, so it gets the plain average, as every map does in WebGL.
 */
export function textureKinds(materials: GlbMaterial[], textureCount: number): MapKind[] {
  const kinds: Array<MapKind | undefined> = new Array(textureCount).fill(undefined);
  const use = (index: number, kind: MapKind) => {
    if (index < 0 || index >= textureCount) return;
    kinds[index] = (kinds[index] ?? kind) === kind ? kind : 'data';
  };
  for (const m of materials) {
    use(m.baseColorTexture, 'color');
    use(m.emissiveTexture, 'color');
    use(m.normalTexture, 'normal');
    use(m.metallicRoughnessTexture, 'data');
    use(m.occlusionTexture, 'data');
  }
  return kinds.map(k => k ?? 'data');
}

export interface MipGenerator {
  /** Fill every level below 0 of an rgba8unorm texture that has RENDER_ATTACHMENT usage. */
  generate(tex: GpuAny, kind: MapKind): void;
}

/** Compiles the downsampling pipeline, so create one per device and keep it. */
export function createMipGenerator(device: GpuAny): MipGenerator {
  const module = device.createShaderModule({ code: MIP_WGSL });
  const pipe = device.createRenderPipeline({
    layout: 'auto',
    vertex: { module, entryPoint: 'vsMain' },
    fragment: { module, entryPoint: 'fsMain', targets: [{ format: 'rgba8unorm' }] },
    primitive: { topology: 'triangle-list' },
  });
  const layout = pipe.getBindGroupLayout(0);

  return {
    generate(tex, kind) {
      const encoder = device.createCommandEncoder();
      let src = tex.createView({ baseMipLevel: 0, mipLevelCount: 1 });
      for (let level = 1; level < tex.mipLevelCount; level++) {
        const dst = tex.createView({ baseMipLevel: level, mipLevelCount: 1 });
        const pass = encoder.beginRenderPass({ colorAttachments: [{ view: dst, loadOp: 'clear', storeOp: 'store' }] });
        pass.setPipeline(pipe);
        pass.setBindGroup(0, device.createBindGroup({ layout, entries: [{ binding: 0, resource: src }] }));
        pass.draw(3, 1, 0, KIND_ID[kind]);
        pass.end();
        src = dst;
      }
      device.queue.submit([encoder.finish()]);
    },
  };
}
