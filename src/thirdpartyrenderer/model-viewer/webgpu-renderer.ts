// webgpu-renderer.ts - Native WebGPU (Direct3D 12 / Vulkan / Metal) PBR + AgX renderer
// with 4x MSAA, hardware depth32float comparison shadow map, 256x256 GPU noise LUT,
// Early-Z front-to-back pass ordering, GPU skeletal skinning, and full Rig Tester parity.

import { M4, quatFromEulerXYZ, quatMul, quatNormalize } from './math.js';
import type { Quat, Vec3 } from './math.js';
import { defaultMaterial, evaluateAnimation, inspectRig, packPunctualLights } from './gltf.js';
import type { GlbMaterial, ParsedGlb, RigInfo } from './gltf.js';
import { createMipGenerator, mipLevelCount, textureKinds } from './mipmaps.js';
import type { MapKind, MipGenerator } from './mipmaps.js';
import type { ExternalTextures, ViewerScene } from './options.js';
import { buildTerrainMesh, getNoiseLutData, NOISE_LUT_SIZE, SCENE_IDS } from './scenes.js';
import { StudioRenderer } from './renderer.js';

// Minimal self-contained WebGPU DOM interfaces (zero external @webgpu/types dependency needed).
/* eslint-disable @typescript-eslint/no-explicit-any */
type GpuAny = any;

export type AnyStudioRenderer = StudioRenderer | WebGpuStudioRenderer;

export interface RendererInitOptions {
  yaw: number;
  pitch: number;
  distance?: number;
  animate: boolean;
  autoRotate: boolean;
  showFloor: boolean;
  showGrid: boolean;
  hover?: number;
  scene?: ViewerScene;
}

const GPUBufferUsageFlags = {
  COPY_DST: 0x0008,
  INDEX: 0x0010,
  VERTEX: 0x0020,
  UNIFORM: 0x0040,
} as const;

const GPUTextureUsageFlags = {
  COPY_DST: 0x02,
  TEXTURE_BINDING: 0x04,
  RENDER_ATTACHMENT: 0x10,
} as const;

const GPUShaderStageFlags = {
  VERTEX: 0x1,
  FRAGMENT: 0x2,
} as const;

const MAX_JOINTS = 64;
const MAX_PUNCTUAL_LIGHTS = 16;
const MSAA_SAMPLES = 4;
const SHADOW_SIZE = 1024;
const MAT_STRIDE = 256; // WebGPU minUniformBufferOffsetAlignment

/** WebGPU [0, 1] clip-space perspective matrix (column-major). */
function perspZeroToOne(fovRad: number, aspect: number, near: number, far: number): Float32Array {
  const f = 1.0 / Math.tan(fovRad * 0.5);
  const nf = 1.0 / (near - far);
  return new Float32Array([
    f / aspect, 0, 0, 0,
    0, f, 0, 0,
    0, 0, far * nf, -1,
    0, 0, far * near * nf, 0,
  ]);
}

/** WebGPU [0, 1] clip-space orthographic matrix (column-major). */
function orthoZeroToOne(l: number, r: number, b: number, t: number, near: number, far: number): Float32Array {
  const rl = 1 / (r - l);
  const tb = 1 / (t - b);
  const fn = 1 / (far - near);
  return new Float32Array([
    2 * rl, 0, 0, 0,
    0, 2 * tb, 0, 0,
    0, 0, -fn, 0,
    -(r + l) * rl, -(t + b) * tb, -near * fn, 1,
  ]);
}

async function decodeBitmap(bytes: Uint8Array, mimeType: string): Promise<ImageBitmap> {
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  const blob = new Blob([copy], { type: mimeType || 'image/png' });
  return await createImageBitmap(blob, { premultiplyAlpha: 'none', colorSpaceConversion: 'none' });
}

// ============================================================================
// Shared WGSL Shader Library (AgX Punchy + PBR + Clearcoat + 5 Scenic Worlds)
// ============================================================================

const AGX_WGSL = `
fn agx(c: vec3<f32>) -> vec3<f32> {
  let M = mat3x3<f32>(
    vec3<f32>(0.842479062253094, 0.0423282422610123, 0.0423756549057051),
    vec3<f32>(0.0784335999999992, 0.878468636469772, 0.0784336),
    vec3<f32>(0.0792237451477643, 0.0791661274605434, 0.879142973793104)
  );
  let MI = mat3x3<f32>(
    vec3<f32>(1.19687900512017, -0.0528968517574562, -0.0529716355144438),
    vec3<f32>(-0.0980208811401368, 1.15190312990417, -0.0980434501171241),
    vec3<f32>(-0.0990297440797205, -0.0989611768448433, 1.15107367264116)
  );
  var v = M * max(c, vec3<f32>(1e-10));
  v = (clamp(log2(v), vec3<f32>(-12.47393), vec3<f32>(4.026069)) + vec3<f32>(12.47393)) / 16.5;
  let v2 = v * v;
  let v4 = v2 * v2;
  v = 15.5 * v4 * v2 - 40.14 * v4 * v + 31.96 * v4 - 6.868 * v2 * v + 0.4298 * v2 + 0.1191 * v - 0.00232;
  let outCol = clamp(MI * v, vec3<f32>(0.0), vec3<f32>(1.0));
  let punch = pow(max(outCol, vec3<f32>(1e-5)), vec3<f32>(1.18));
  let luma = dot(punch, vec3<f32>(0.2126, 0.7152, 0.0722));
  return clamp(mix(vec3<f32>(luma), punch, 1.24), vec3<f32>(0.0), vec3<f32>(1.0));
}
`;

const SHADOW_WGSL = `
struct ShadowUni {
  lightMVP: mat4x4<f32>,
  hasSkin: f32,
  _p0: f32,
  _p1: f32,
  _p2: f32,
};
struct JointBuf {
  rows: array<vec4<f32>, ${MAX_JOINTS * 3}>,
};
@group(0) @binding(0) var<uniform> shUni: ShadowUni;
@group(0) @binding(1) var<uniform> joints: JointBuf;

struct VsIn {
  @location(0) pos: vec3<f32>,
  @location(4) jIdx: vec4<f32>,
  @location(5) jWgt: vec4<f32>,
};

@vertex
fn vsMain(in: VsIn) -> @builtin(position) vec4<f32> {
  var p = in.pos;
  if (shUni.hasSkin > 0.5) {
    let j0 = i32(in.jIdx.x) * 3;
    let j1 = i32(in.jIdx.y) * 3;
    let j2 = i32(in.jIdx.z) * 3;
    let j3 = i32(in.jIdx.w) * 3;
    let r0 = joints.rows[j0] * in.jWgt.x + joints.rows[j1] * in.jWgt.y + joints.rows[j2] * in.jWgt.z + joints.rows[j3] * in.jWgt.w;
    let r1 = joints.rows[j0 + 1] * in.jWgt.x + joints.rows[j1 + 1] * in.jWgt.y + joints.rows[j2 + 1] * in.jWgt.z + joints.rows[j3 + 1] * in.jWgt.w;
    let r2 = joints.rows[j0 + 2] * in.jWgt.x + joints.rows[j1 + 2] * in.jWgt.y + joints.rows[j2 + 2] * in.jWgt.z + joints.rows[j3 + 2] * in.jWgt.w;
    let hp = vec4<f32>(p, 1.0);
    p = vec3<f32>(dot(r0, hp), dot(r1, hp), dot(r2, hp));
  }
  return shUni.lightMVP * vec4<f32>(p, 1.0);
}
`;

const MODEL_WGSL = `
const PI: f32 = 3.14159265359;
const SHADOW_TEXEL: f32 = 1.0 / 1024.0;

struct FrameUni {
  vp: mat4x4<f32>,
  lightVP: mat4x4<f32>,
  camPos: vec3<f32>,
  scene: f32,
  teamCol: vec3<f32>,
  time: f32,
  hasTeamEmi: f32,
  hasShadow: f32,
  shadowR: f32,
  showGrid: f32,
};

struct DrawUni {
  model: mat4x4<f32>,
  normCol0: vec4<f32>,
  normCol1: vec4<f32>,
  normCol2: vec4<f32>,
  baseColor: vec4<f32>,
  emissive: vec3<f32>,
  emissiveStrength: f32,
  metallic: f32,
  roughness: f32,
  normalScale: f32,
  occlusionStrength: f32,
  clearcoat: f32,
  clearcoatRoughness: f32,
  dielectricF0: f32,
  hasNormalMap: f32,
  alphaCutoff: f32,
  hasSkin: f32,
  mode: f32,
  isLinearSrgbOut: f32,
};

struct JointBuf {
  rows: array<vec4<f32>, ${MAX_JOINTS * 3}>,
};

struct PunctualLightsBuf {
  count: f32,
  _p0: f32,
  _p1: f32,
  _p2: f32,
  data: array<vec4<f32>, ${MAX_PUNCTUAL_LIGHTS * 4}>,
};

@group(0) @binding(0) var<uniform> frame: FrameUni;
@group(0) @binding(1) var<uniform> joints: JointBuf;
@group(0) @binding(2) var shadowTex: texture_depth_2d;
@group(0) @binding(3) var shadowSamp: sampler_comparison;
@group(0) @binding(4) var noiseTex: texture_2d<f32>;
@group(0) @binding(5) var noiseSamp: sampler;
@group(0) @binding(6) var teamEmiTex: texture_2d<f32>;
@group(0) @binding(7) var teamEmiSamp: sampler;
@group(0) @binding(8) var<uniform> pLights: PunctualLightsBuf;

@group(1) @binding(0) var<uniform> draw: DrawUni;

@group(2) @binding(0) var albTex: texture_2d<f32>;
@group(2) @binding(1) var ormTex: texture_2d<f32>;
@group(2) @binding(2) var nrmTex: texture_2d<f32>;
@group(2) @binding(3) var emiTex: texture_2d<f32>;
@group(2) @binding(4) var matSamp: sampler;

struct VsIn {
  @location(0) pos: vec3<f32>,
  @location(1) norm: vec3<f32>,
  @location(2) tan: vec4<f32>,
  @location(3) uv: vec2<f32>,
  @location(4) jIdx: vec4<f32>,
  @location(5) jWgt: vec4<f32>,
};

struct VsOut {
  @builtin(position) clipPos: vec4<f32>,
  @location(0) worldPos: vec3<f32>,
  @location(1) norm: vec3<f32>,
  @location(2) tan: vec4<f32>,
  @location(3) uv: vec2<f32>,
  @location(4) lightPos: vec4<f32>,
};

@vertex
fn vsMain(in: VsIn) -> VsOut {
  var pos = in.pos;
  var nrm = in.norm;
  var txyz = in.tan.xyz;
  if (draw.hasSkin > 0.5) {
    let j0 = i32(in.jIdx.x) * 3;
    let j1 = i32(in.jIdx.y) * 3;
    let j2 = i32(in.jIdx.z) * 3;
    let j3 = i32(in.jIdx.w) * 3;
    let r0 = joints.rows[j0] * in.jWgt.x + joints.rows[j1] * in.jWgt.y + joints.rows[j2] * in.jWgt.z + joints.rows[j3] * in.jWgt.w;
    let r1 = joints.rows[j0 + 1] * in.jWgt.x + joints.rows[j1 + 1] * in.jWgt.y + joints.rows[j2 + 1] * in.jWgt.z + joints.rows[j3 + 1] * in.jWgt.w;
    let r2 = joints.rows[j0 + 2] * in.jWgt.x + joints.rows[j1 + 2] * in.jWgt.y + joints.rows[j2 + 2] * in.jWgt.z + joints.rows[j3 + 2] * in.jWgt.w;
    let hp = vec4<f32>(pos, 1.0);
    pos = vec3<f32>(dot(r0, hp), dot(r1, hp), dot(r2, hp));
    nrm = vec3<f32>(dot(r0.xyz, nrm), dot(r1.xyz, nrm), dot(r2.xyz, nrm));
    txyz = vec3<f32>(dot(r0.xyz, txyz), dot(r1.xyz, txyz), dot(r2.xyz, txyz));
  }
  let wp = draw.model * vec4<f32>(pos, 1.0);
  let nMat = mat3x3<f32>(draw.normCol0.xyz, draw.normCol1.xyz, draw.normCol2.xyz);
  var out: VsOut;
  out.worldPos = wp.xyz;
  out.norm = normalize(nMat * nrm);
  out.tan = vec4<f32>(normalize(nMat * txyz), in.tan.w);
  out.uv = in.uv;
  out.lightPos = frame.lightVP * wp;
  out.clipPos = frame.vp * wp;
  return out;
}

${AGX_WGSL}

fn F_Schlick(u: f32, f0: vec3<f32>) -> vec3<f32> {
  let m = clamp(1.0 - u, 0.0, 1.0);
  let m2 = m * m;
  return f0 + (1.0 - f0) * (m2 * m2 * m);
}

fn envBRDFApprox(f0: vec3<f32>, rough: f32, NoV: f32) -> vec3<f32> {
  let c0 = vec4<f32>(-1.0, -0.0275, -0.572, 0.022);
  let c1 = vec4<f32>( 1.0,  0.0425,  1.040, -0.040);
  let r = rough * c0 + c1;
  let a004 = min(r.x * r.x, exp2(-9.28 * NoV)) * r.x + r.y;
  let ab = vec2<f32>(-1.04, 1.04) * a004 + r.zw;
  return max(f0 * ab.x + ab.y, vec3<f32>(0.0));
}

fn studioPanel(R: vec3<f32>, dir: vec3<f32>, size: f32, rough: f32) -> f32 {
  let d = max(dot(R, normalize(dir)), 0.0);
  let r2 = rough * rough;
  let edgeSoft = mix(0.012, 0.26, r2);
  let crisp = smoothstep(1.0 - size - edgeSoft, 1.0 - size * 0.25 + 0.008, d) * (1.0 - 0.58 * rough);
  let gloss = pow(d, mix(160.0, 2.2, r2)) * mix(1.35, 0.28, rough);
  return crisp + gloss;
}

fn sampleSceneIBL(R: vec3<f32>, rough: f32, scene: f32) -> vec3<f32> {
  if (scene > 5.5) {
    // 6: Interior dark-room reflection probe (black open vault above so flat floors stay mirror-obsidian,
    // with subtle grazing cyan console & 3200K amber horizon reflections on vertical/beveled hardware)
    var env = mix(vec3<f32>(0.008, 0.006, 0.004), vec3<f32>(0.004, 0.006, 0.010), smoothstep(-0.35, 0.55, R.y));
    let horiz = exp(-abs(R.y) * mix(10.0, 2.5, rough));
    env += vec3<f32>(0.06, 0.18, 0.28) * horiz * smoothstep(-0.2, 0.8, R.z);
    env += vec3<f32>(0.18, 0.10, 0.03) * horiz * smoothstep(0.4, -0.6, R.z);
    env += vec3<f32>(0.22, 0.26, 0.32) * studioPanel(R, vec3<f32>(-0.88,  0.18,  0.15), 0.10, rough);
    env += vec3<f32>(0.22, 0.26, 0.32) * studioPanel(R, vec3<f32>( 0.88,  0.18,  0.15), 0.10, rough);
    return env;
  }
  if (scene > 4.5) {
    var env = mix(vec3<f32>(0.035, 0.115, 0.185), vec3<f32>(0.14, 0.38, 0.72), smoothstep(-0.22, 0.65, R.y));
    let horizon = exp(-abs(R.y - 0.04) * mix(16.0, 2.2, rough));
    env += vec3<f32>(0.96, 0.78, 0.56) * horizon * (1.0 - 0.44 * rough);
    env += vec3<f32>(3.05, 2.55, 1.98) * studioPanel(R, vec3<f32>(-0.46, 0.34, 0.82), 0.08, rough);
    env += vec3<f32>(0.88, 1.28, 1.72) * studioPanel(R, vec3<f32>( 0.72, 0.44, 0.52), 0.13, rough);
    env += vec3<f32>(1.85, 1.70, 1.48) * studioPanel(R, vec3<f32>( 0.00, 0.42, -0.90), 0.10, rough);
    return env;
  }
  if (scene > 3.5) {
    var env = mix(vec3<f32>(0.045, 0.125, 0.310), vec3<f32>(0.006, 0.010, 0.022), smoothstep(-0.55, 0.35, R.y));
    env += vec3<f32>(3.30, 3.00, 2.55) * studioPanel(R, vec3<f32>(-0.48, 0.56, 0.67), 0.055, rough);
    env += vec3<f32>(0.42, 0.72, 1.38) * studioPanel(R, vec3<f32>( 0.15, -0.78, -0.60), 0.28, rough);
    env += vec3<f32>(1.15, 1.24, 1.45) * studioPanel(R, vec3<f32>( 0.00, 0.42, -0.91), 0.09, rough);
    return env;
  }
  if (scene > 2.5) {
    var env = mix(vec3<f32>(0.012, 0.048, 0.075), vec3<f32>(0.16, 0.52, 0.60), smoothstep(-0.25, 0.72, R.y));
    env += vec3<f32>(1.50, 2.30, 2.40) * studioPanel(R, vec3<f32>(-0.20, 0.94, 0.26), 0.20, rough);
    env += vec3<f32>(0.50, 1.08, 1.24) * studioPanel(R, vec3<f32>( 0.68, 0.40, 0.54), 0.16, rough);
    env += vec3<f32>(0.62, 1.18, 1.32) * studioPanel(R, vec3<f32>( 0.00, 0.50, -0.86), 0.14, rough);
    return env;
  }
  if (scene > 1.5) {
    var env = mix(vec3<f32>(0.26, 0.30, 0.40), vec3<f32>(0.14, 0.34, 0.68), smoothstep(-0.28, 0.65, R.y));
    let horizon = exp(-abs(R.y - 0.05) * mix(16.0, 2.2, rough));
    env += vec3<f32>(0.95, 0.72, 0.48) * horizon * (1.0 - 0.45 * rough);
    env += vec3<f32>(2.95, 2.45, 1.90) * studioPanel(R, vec3<f32>(-0.52, 0.38, 0.76), 0.08, rough);
    env += vec3<f32>(0.90, 1.24, 1.75) * studioPanel(R, vec3<f32>( 0.72, 0.44, 0.52), 0.13, rough);
    env += vec3<f32>(1.90, 1.65, 1.38) * studioPanel(R, vec3<f32>( 0.00, 0.42, -0.90), 0.10, rough);
    return env;
  }
  if (scene > 0.5) {
    var env = mix(vec3<f32>(0.085, 0.080, 0.072), vec3<f32>(0.16, 0.36, 0.68), smoothstep(-0.25, 0.65, R.y));
    let horizon = exp(-abs(R.y - 0.08) * mix(18.0, 2.4, rough));
    env += vec3<f32>(0.84, 0.70, 0.54) * horizon * (1.0 - 0.48 * rough);
    env += vec3<f32>(2.85, 2.50, 2.05) * studioPanel(R, vec3<f32>(-0.48, 0.50, 0.72), 0.09, rough);
    env += vec3<f32>(0.92, 1.22, 1.65) * studioPanel(R, vec3<f32>(-0.74, 0.40, 0.52), 0.12, rough);
    env += vec3<f32>(1.95, 1.80, 1.60) * studioPanel(R, vec3<f32>( 0.00, 0.46, -0.89), 0.09, rough);
    return env;
  }
  var env = mix(vec3<f32>(0.018, 0.021, 0.027), vec3<f32>(0.095, 0.110, 0.135), smoothstep(-0.28, 0.65, R.y));
  let horizon = exp(-abs(R.y - 0.11) * mix(22.0, 2.6, rough));
  env += vec3<f32>(0.55, 0.62, 0.72) * horizon * (1.0 - 0.55 * rough);
  env += vec3<f32>(1.85, 1.82, 1.78) * studioPanel(R, vec3<f32>( 0.00,  0.98,  0.14), 0.10, rough);
  env += vec3<f32>(2.80, 2.55, 2.25) * studioPanel(R, vec3<f32>(-0.55,  0.62,  0.56), 0.08, rough);
  env += vec3<f32>(0.95, 1.18, 1.55) * studioPanel(R, vec3<f32>( 0.74,  0.40,  0.54), 0.10, rough);
  env += vec3<f32>(2.15, 2.02, 1.85) * studioPanel(R, vec3<f32>( 0.00,  0.46, -0.89), 0.08, rough);
  return env;
}

fn areaLight(
  N: vec3<f32>, geomN: vec3<f32>, V: vec3<f32>, P: vec3<f32>,
  lpos: vec3<f32>, lcol: vec3<f32>, watts: f32,
  alb: vec3<f32>, rough: f32, metal: f32, f0: vec3<f32>, coat: f32, coatRough: f32
) -> vec3<f32> {
  let lv = lpos - P;
  let dist = max(1.5, length(lv));
  let L = lv / dist;
  let ldir = normalize(lpos - vec3<f32>(0.0, 1.4, 0.0));
  let spotCos = clamp(dot(L, ldir), 0.0, 1.0);
  let rad = (watts / PI) * pow(spotCos, 1.15) / (dist * dist) * lcol;
  let H = normalize(V + L);
  let NoV = abs(dot(N, V)) + 1e-5;
  let NoL = clamp(dot(N, L), 0.0, 1.0);
  let NoH = clamp(dot(N, H), 0.0, 1.0);
  let LoH = clamp(dot(L, H), 0.0, 1.0);
  if (NoL <= 0.0) { return vec3<f32>(0.0); }
  let alpha = max(rough * rough, 0.004);
  let alphaP = clamp(alpha + 0.32 / dist, 0.014, 1.0);
  let a2 = alphaP * alphaP;
  let f = (NoH * a2 - NoH) * NoH + 1.0;
  let D = a2 / max(PI * f * f, 1e-6);
  let Vis = 0.5 / max(NoL * sqrt(NoV * NoV * (1.0 - a2) + a2) + NoV * sqrt(NoL * NoL * (1.0 - a2) + a2), 1e-5);
  let F = F_Schlick(LoH, f0);
  let kd = (1.0 - F) * (1.0 - metal);
  let baseBrdf = (kd * alb / PI + D * Vis * F) * NoL;
  if (coat > 0.001) {
    let cNoL = clamp(dot(geomN, L), 0.0, 1.0);
    let cNoH = clamp(dot(geomN, H), 0.0, 1.0);
    let ca = max(coatRough * coatRough, 0.004);
    let ca2 = ca * ca;
    let cf = (cNoH * ca2 - cNoH) * cNoH + 1.0;
    let cD = ca2 / max(PI * cf * cf, 1e-6);
    let cVis = 0.25 / max(LoH * LoH, 0.06);
    let cF = F_Schlick(LoH, vec3<f32>(0.04)).x * coat;
    return (baseBrdf * (1.0 - cF) + vec3<f32>(cD * cVis * cF * cNoL)) * rad;
  }
  return baseBrdf * rad;
}

fn evalPunctualLights(
  N: vec3<f32>, geomN: vec3<f32>, V: vec3<f32>, P: vec3<f32>,
  alb: vec3<f32>, rough: f32, metal: f32, f0: vec3<f32>, coat: f32, coatRough: f32
) -> vec3<f32> {
  if (pLights.count < 0.5) { return vec3<f32>(0.0); }
  var sum = vec3<f32>(0.0);
  let NoV = abs(dot(N, V)) + 1e-5;
  let alpha = max(rough * rough, 0.004);
  let cnt = i32(pLights.count + 0.5);
  for (var i = 0; i < ${MAX_PUNCTUAL_LIGHTS}; i++) {
    if (i >= cnt) { break; }
    let v0 = pLights.data[i * 4];
    let v1 = pLights.data[i * 4 + 1];
    let v2 = pLights.data[i * 4 + 2];
    let v3 = pLights.data[i * 4 + 3];
    var L = vec3<f32>(0.0, 1.0, 0.0);
    var dist = 10.0;
    var atten = 1.0;
    if (v2.w > 1.5) {
      L = normalize(v0.xyz);
    } else {
      let lv = v0.xyz - P;
      let d2 = dot(lv, lv);
      dist = sqrt(max(d2, 1e-6));
      if (v0.w > 0.0 && dist >= v0.w) { continue; }
      L = lv / dist;
      let minD = max(v3.z, 0.04);
      atten = 1.0 / max(d2, minD * minD);
      if (v0.w > 0.0) {
        let rr = dist / v0.w;
        let r4 = rr * rr * rr * rr;
        let win = clamp(1.0 - r4, 0.0, 1.0);
        atten *= win * win;
      }
      if (v2.w > 0.5) {
        let cd = dot(v2.xyz, -L);
        let ang = clamp(cd * v3.x + v3.y, 0.0, 1.0);
        atten *= ang * ang;
      }
    }
    let NoL = clamp(dot(N, L), 0.0, 1.0);
    if (NoL <= 0.0 || atten <= 1e-5) { continue; }
    let rad = v1.rgb * (v1.w * atten);
    let H = normalize(V + L);
    let NoH = clamp(dot(N, H), 0.0, 1.0);
    let LoH = clamp(dot(L, H), 0.0, 1.0);
    let alphaP = clamp(alpha + v3.z * 0.75 / dist, 0.022, 1.0);
    let a2 = alphaP * alphaP;
    let f = (NoH * a2 - NoH) * NoH + 1.0;
    let D = a2 / max(PI * f * f, 1e-6);
    let Vis = 0.5 / max(NoL * sqrt(NoV * NoV * (1.0 - a2) + a2) + NoV * sqrt(NoL * NoL * (1.0 - a2) + a2), 1e-5);
    let F = F_Schlick(LoH, f0);
    let kd = (1.0 - F) * (1.0 - metal);
    var brdf = (kd * alb / PI + D * Vis * F) * NoL;
    if (coat > 0.001) {
      let cNoL = clamp(dot(geomN, L), 0.0, 1.0);
      let cNoH = clamp(dot(geomN, H), 0.0, 1.0);
      let ca = clamp(coatRough * coatRough + 0.12 / dist, 0.006, 1.0);
      let ca2 = ca * ca;
      let cf = (cNoH * ca2 - cNoH) * cNoH + 1.0;
      let cD = ca2 / max(PI * cf * cf, 1e-6);
      let cVis = 0.25 / max(LoH * LoH, 0.06);
      let cF = F_Schlick(LoH, vec3<f32>(0.04)).x * coat;
      brdf = brdf * (1.0 - cF) + vec3<f32>(cD * cVis * cF * cNoL);
    }
    sum += brdf * rad;
  }
  return sum;
}

fn sampleShadowHw(lightPos: vec4<f32>, N: vec3<f32>, L: vec3<f32>) -> f32 {
  if (frame.hasShadow < 0.5) { return 1.0; }
  let ndc = lightPos.xyz / max(lightPos.w, 1e-5);
  let uv = vec2<f32>(ndc.x * 0.5 + 0.5, 0.5 - ndc.y * 0.5);
  if (uv.x <= 0.002 || uv.x >= 0.998 || uv.y <= 0.002 || uv.y >= 0.998 || ndc.z <= 0.0 || ndc.z >= 1.0) {
    return 1.0;
  }
  let NoL = clamp(dot(N, L), 0.0, 1.0);
  let bias = max(0.0038 * (1.0 - NoL), 0.0012);
  let z = ndc.z - bias;
  let r = SHADOW_TEXEL * 1.25;
  var vis = 0.0;
  vis += textureSampleCompareLevel(shadowTex, shadowSamp, uv + vec2<f32>(-0.942, -0.399) * r, z);
  vis += textureSampleCompareLevel(shadowTex, shadowSamp, uv + vec2<f32>( 0.945, -0.768) * r, z);
  vis += textureSampleCompareLevel(shadowTex, shadowSamp, uv + vec2<f32>(-0.094,  0.929) * r, z);
  vis += textureSampleCompareLevel(shadowTex, shadowSamp, uv + vec2<f32>( 0.344,  0.293) * r, z);
  return vis * 0.25;
}

@fragment
fn fsMain(in: VsOut, @builtin(front_facing) frontFacing: bool) -> @location(0) vec4<f32> {
  // Sample all material textures unconditionally in uniform control flow for full hardware mipmaps + anisotropy!
  let albSample = textureSample(albTex, matSamp, in.uv);
  let ormSample = textureSample(ormTex, matSamp, in.uv);
  let nrmSample = textureSample(nrmTex, matSamp, in.uv);
  let emiSampleRaw = textureSample(emiTex, matSamp, in.uv);
  let teamEmiSample = textureSample(teamEmiTex, teamEmiSamp, in.uv);

  let V = normalize(frame.camPos - in.worldPos);
  let KEY  = vec3<f32>(-5.5, 8.8,  8.2);
  let FILL = vec3<f32>( 8.5, 5.5,  6.5);
  let RIM  = vec3<f32>( 0.0, 6.5, -8.8);
  let KEYC = vec3<f32>(1.0, 0.95, 0.87);
  let FILC = vec3<f32>(0.74, 0.86, 1.0);
  let RIMC = vec3<f32>(0.98, 0.91, 0.82);

  if (draw.mode > 1.5) {
    var alb = vec3<f32>(0.030, 0.033, 0.038);
    if (frame.showGrid > 0.5) {
      let gcell = abs(fract(in.worldPos.xz - 0.5) - 0.5);
      let gln = 1.0 - smoothstep(0.014, 0.042, min(gcell.x, gcell.y));
      alb += vec3<f32>(0.018 * gln * exp(-dot(in.worldPos.xz, in.worldPos.xz) * 0.025));
    }
    let N = vec3<f32>(0.0, 1.0, 0.0);
    let rr = length(in.worldPos.xz) / max(frame.shadowR, 0.8);
    let contact = 1.0 - 0.34 * exp(-rr * rr * 1.6);
    let shFloor = sampleShadowHw(in.lightPos, N, normalize(KEY - in.worldPos));
    let keyVis = mix(0.24, 1.0, shFloor) * contact;
    let f0 = vec3<f32>(0.04);
    let col = alb * vec3<f32>(0.022, 0.025, 0.030) * contact
      + areaLight(N, N, V, in.worldPos, KEY,  KEYC, 2200.0, alb, 0.62, 0.0, f0, 0.0, 0.1) * keyVis
      + areaLight(N, N, V, in.worldPos, FILL, FILC,  480.0, alb, 0.62, 0.0, f0, 0.0, 0.1) * (0.6 + 0.4 * contact)
      + areaLight(N, N, V, in.worldPos, RIM,  RIMC, 1050.0, alb, 0.62, 0.0, f0, 0.0, 0.1) * (0.6 + 0.4 * contact);
    return vec4<f32>(agx(col * 0.92), 1.0);
  }

  let alpha = albSample.a * draw.baseColor.a;
  if (draw.alphaCutoff > 0.0 && alpha < draw.alphaCutoff) {
    discard;
  }

  let linAlb = pow(max(albSample.rgb, vec3<f32>(1e-5)), vec3<f32>(2.2)) * draw.baseColor.rgb;
  var baseCol = linAlb;
  if (frame.teamCol.r >= 0.0) {
    let mask = select(0.65, teamEmiSample.r, frame.hasTeamEmi > 0.5);
    let baseLum = max(dot(linAlb, vec3<f32>(0.2126, 0.7152, 0.0722)), 1e-4) / 0.12;
    let recolored = clamp(frame.teamCol * baseLum, vec3<f32>(0.0), vec3<f32>(1.0));
    baseCol = mix(linAlb, recolored, mask);
  }

  let ao = mix(1.0, 0.12 + 0.88 * ormSample.r, draw.occlusionStrength);
  let rough = clamp(ormSample.g * draw.roughness, 0.06, 0.98);
  var metal = clamp(ormSample.b * draw.metallic, 0.0, 1.0);
  if (frame.scene > 5.5 && draw.mode > 0.5 && draw.mode < 1.5) {
    baseCol = pow(max(baseCol, vec3<f32>(1e-6)), vec3<f32>(1.55));
    if (metal > 0.08) { metal = clamp(metal * 2.15, 0.0, 0.95); }
  }

  var geomN = normalize(in.norm);
  if (!frontFacing) { geomN = -geomN; }
  var N = geomN;
  if (draw.hasNormalMap > 0.5) {
    var T = normalize(in.tan.xyz);
    T = normalize(T - N * dot(N, T));
    let B = cross(N, T) * in.tan.w;
    var mapN = nrmSample.xyz * 2.0 - 1.0;
    mapN = vec3<f32>(mapN.xy * draw.normalScale, mapN.z);
    mapN = normalize(mapN);
    N = normalize(T * mapN.x + B * mapN.y + N * mapN.z);
  }

  let NoV = max(dot(N, V), 1e-4);
  let R = reflect(-V, N);
  let metalSpecCol = select(baseCol, max(baseCol, vec3<f32>(0.036, 0.044, 0.055)), frame.scene > 5.5);
  let f0 = mix(vec3<f32>(draw.dielectricF0), metalSpecCol, metal);
  let coat = clamp(draw.clearcoat, 0.0, 1.0);
  let coatRough = clamp(draw.clearcoatRoughness, 0.04, 1.0);

  let sc = frame.scene;
  let sh = select(sampleShadowHw(in.lightPos, geomN, normalize(KEY - in.worldPos)), 1.0, sc > 5.5);
  let keyShadow = select(mix(0.12, 1.0, sh), 1.0, sc > 5.5);

  var kCol = KEYC;
  var fCol = FILC;
  var rCol = RIMC;
  var ambBot = vec3<f32>(0.022, 0.026, 0.032);
  var ambTop = vec3<f32>(0.115, 0.125, 0.148);
  if (sc > 5.5) {
    kCol = vec3<f32>(0.96, 0.96, 1.00); fCol = vec3<f32>(0.72, 0.86, 1.00); rCol = vec3<f32>(1.00, 0.88, 0.72);
    ambBot = vec3<f32>(0.010, 0.012, 0.016); ambTop = vec3<f32>(0.026, 0.034, 0.046);
  } else if (sc > 4.5) {
    kCol = vec3<f32>(1.08, 0.96, 0.82); fCol = vec3<f32>(0.62, 0.86, 1.06); rCol = vec3<f32>(1.00, 0.90, 0.78);
    ambBot = vec3<f32>(0.055, 0.135, 0.195); ambTop = vec3<f32>(0.140, 0.255, 0.420);
  } else if (sc > 3.5) {
    kCol = vec3<f32>(1.06, 1.00, 0.92); fCol = vec3<f32>(0.30, 0.56, 1.05); rCol = vec3<f32>(0.84, 0.92, 1.06);
    ambBot = vec3<f32>(0.055, 0.130, 0.280); ambTop = vec3<f32>(0.025, 0.032, 0.055);
  } else if (sc > 2.5) {
    kCol = vec3<f32>(0.60, 0.98, 1.00); fCol = vec3<f32>(0.22, 0.64, 0.76); rCol = vec3<f32>(0.54, 0.92, 0.96);
    ambBot = vec3<f32>(0.022, 0.082, 0.108); ambTop = vec3<f32>(0.105, 0.300, 0.350);
  } else if (sc > 1.5) {
    kCol = vec3<f32>(1.08, 0.92, 0.76); fCol = vec3<f32>(0.66, 0.84, 1.06); rCol = vec3<f32>(1.06, 0.88, 0.70);
    ambBot = vec3<f32>(0.145, 0.155, 0.190); ambTop = vec3<f32>(0.130, 0.225, 0.380);
  } else if (sc > 0.5) {
    kCol = vec3<f32>(1.06, 0.95, 0.82); fCol = vec3<f32>(0.68, 0.84, 1.04); rCol = vec3<f32>(1.00, 0.90, 0.78);
    ambBot = vec3<f32>(0.070, 0.064, 0.056); ambTop = vec3<f32>(0.130, 0.220, 0.360);
  }

  let hasPunctual = pLights.count > 0.5;
  let extScale = select(select(1.0, 0.55, hasPunctual), select(0.08, 0.035, hasPunctual), sc > 5.5);
  var lo = (
      areaLight(N, geomN, V, in.worldPos, KEY,  kCol, 2550.0, baseCol, rough, metal, f0, coat, coatRough) * keyShadow * (0.28 + 0.72 * ao)
    + areaLight(N, geomN, V, in.worldPos, FILL, fCol,  560.0, baseCol, rough, metal, f0, coat, coatRough) * (0.22 + 0.78 * ao)
    + areaLight(N, geomN, V, in.worldPos, RIM,  rCol, 1350.0, baseCol, rough, metal, f0, coat, coatRough) * (0.22 + 0.78 * ao)
  ) * extScale
    + evalPunctualLights(N, geomN, V, in.worldPos, baseCol, rough, metal, f0, coat, coatRough) * (0.26 + 0.74 * ao);
  if (sc > 5.5 && !hasPunctual) {
    lo += areaLight(N, geomN, V, in.worldPos, vec3<f32>( 0.00, 1.15,  0.15), vec3<f32>(0.95, 0.96, 1.00), 18.0, baseCol, rough, metal, f0, coat, coatRough) * ao
        + areaLight(N, geomN, V, in.worldPos, vec3<f32>( 0.00, 0.35,  0.25), vec3<f32>(1.00, 0.62, 0.14), 12.0, baseCol, rough, metal, f0, coat, coatRough) * ao
        + areaLight(N, geomN, V, in.worldPos, vec3<f32>( 0.00, 0.55,  1.15), vec3<f32>(0.20, 0.76, 0.98), 14.0, baseCol, rough, metal, f0, coat, coatRough) * ao
        + areaLight(N, geomN, V, in.worldPos, vec3<f32>(-1.15, 0.85, -0.20), vec3<f32>(1.00, 0.90, 0.76), 14.0, baseCol, rough, metal, f0, coat, coatRough) * ao
        + areaLight(N, geomN, V, in.worldPos, vec3<f32>( 1.15, 0.85, -0.20), vec3<f32>(1.00, 0.90, 0.76), 14.0, baseCol, rough, metal, f0, coat, coatRough) * ao;
  }

  let ambIrrad = mix(ambBot, ambTop, clamp(N.y * 0.5 + 0.5, 0.0, 1.0));
  let envSpec = sampleSceneIBL(R, rough, sc) * mix(0.45, 1.0, sh);
  let brdfSpec = envBRDFApprox(f0, rough, NoV);
  let kD = (1.0 - F_Schlick(NoV, f0)) * (1.0 - metal);
  let specAO = clamp(pow(NoV + ao, exp2(-16.0 * rough - 1.0)) - 1.0 + ao, 0.0, 1.0);
  var ibl = kD * ambIrrad * baseCol * ao + envSpec * brdfSpec * specAO;

  if (coat > 0.001) {
    let cNoV = max(dot(geomN, V), 1e-4);
    let cR = reflect(-V, geomN);
    let cF = F_Schlick(cNoV, vec3<f32>(0.04)).x * coat;
    let cEnv = sampleSceneIBL(cR, coatRough, sc) * mix(0.55, 1.0, sh);
    ibl = ibl * (1.0 - cF) + cEnv * cF * specAO;
  }

  if (sc > 2.5 && sc < 3.5) {
    let cp = in.worldPos.xz * 0.85 + vec2<f32>(frame.time * 0.24, -frame.time * 0.16);
    let n0 = textureSampleLevel(noiseTex, noiseSamp, (cp * 1.3 - frame.time * 0.15) * 0.0625, 0.0).r;
    let n1 = textureSampleLevel(noiseTex, noiseSamp, (cp + vec2<f32>(n0)) * 0.0625, 0.0).r;
    let cw = 1.0 - abs(n1 - 0.5) * 4.2;
    let caust = pow(clamp(cw, 0.0, 1.0), 2.5) * smoothstep(0.15, 0.85, N.y);
    ibl += vec3<f32>(0.14, 0.52, 0.58) * baseCol * caust * 0.55;
  }

  let emiLin = pow(max(emiSampleRaw.rgb, vec3<f32>(0.0)), vec3<f32>(2.2));
  let suppressSatinEmi = sc > 5.5 && draw.mode > 0.5 && draw.mode < 1.5;
  let emiBoost = select(1.0, 1.95, sc > 5.5);
  var emi = select(emiLin * draw.emissive * min(draw.emissiveStrength, 2.80) * emiBoost, vec3<f32>(0.0), suppressSatinEmi);
  if (frame.hasTeamEmi > 0.5 && teamEmiSample.g > 0.01) {
    let em = teamEmiSample.g;
    let eCol = mix(vec3<f32>(0.92, 0.22, 0.05), vec3<f32>(1.0, 0.58, 0.20), clamp(em * 1.4, 0.0, 1.0));
    emi += eCol * (em * 2.0);
  }

  return vec4<f32>(agx((ibl + lo) * 0.94 + emi), alpha);
}
`;

const SKY_WGSL = `
struct SkyUni {
  camRight: vec3<f32>,
  tanHalfFov: f32,
  camUp: vec3<f32>,
  aspect: f32,
  camFwd: vec3<f32>,
  scene: f32,
  time: f32,
  _p0: f32,
  _p1: f32,
  _p2: f32,
};

@group(0) @binding(0) var<uniform> sky: SkyUni;
@group(0) @binding(1) var noiseTex: texture_2d<f32>;
@group(0) @binding(2) var noiseSamp: sampler;

struct VsOut {
  @builtin(position) pos: vec4<f32>,
  @location(0) ndc: vec2<f32>,
};

@vertex
fn vsMain(@builtin(vertex_index) vid: u32) -> VsOut {
  var p = array<vec2<f32>, 3>(vec2<f32>(-1.0, -1.0), vec2<f32>(3.0, -1.0), vec2<f32>(-1.0, 3.0));
  var out: VsOut;
  out.ndc = p[vid];
  // z = 1.0 in WebGPU [0, 1] NDC so Early-Z with less-equal skips all pixels behind opaque model & terrain!
  out.pos = vec4<f32>(p[vid], 1.0, 1.0);
  return out;
}

${AGX_WGSL}

fn hash31(p0: vec3<f32>) -> f32 {
  var p = fract(p0 * vec3<f32>(443.897, 441.423, 437.195));
  p += dot(p, p.yzx + 19.19);
  return fract((p.x + p.y) * p.z);
}

fn noise2(p: vec2<f32>) -> f32 { return textureSampleLevel(noiseTex, noiseSamp, p * 0.0625, 0.0).r; }
fn fbm4(p: vec2<f32>) -> f32 { return textureSampleLevel(noiseTex, noiseSamp, p * 0.0625, 0.0).b; }
fn fbm6(p: vec2<f32>) -> f32 {
  let a = textureSampleLevel(noiseTex, noiseSamp, p * 0.0625, 0.0).b;
  let b = textureSampleLevel(noiseTex, noiseSamp, p * 0.25 + vec2<f32>(0.37, 0.71), 0.0).g;
  return a * 0.82 + b * 0.18;
}
fn ridged4(p: vec2<f32>) -> f32 { return textureSampleLevel(noiseTex, noiseSamp, p * 0.0625, 0.0).a; }

fn starLayer(d: vec3<f32>, scale: f32, density: f32, brightness: f32) -> vec3<f32> {
  let p = d * scale;
  let id = floor(p);
  let f = fract(p) - 0.5;
  let r = hash31(id);
  if (r < density) { return vec3<f32>(0.0); }
  let jitter = vec3<f32>(hash31(id + 7.1), hash31(id + 13.7), hash31(id + 29.3)) - 0.5;
  let dist = length(f - jitter * 0.58);
  let core = smoothstep(0.15, 0.012, dist);
  let mag = pow((r - density) / (1.0 - density), 2.2);
  let tint = hash31(id + 53.9);
  let col = mix(vec3<f32>(0.65, 0.82, 1.0), vec3<f32>(1.0, 0.86, 0.64), tint);
  return col * core * mag * brightness;
}

fn sampleCloudPlane(uv: vec2<f32>, sunStep: vec2<f32>, coverage: f32, sunCos: f32, litCol: vec3<f32>, shadowCol: vec3<f32>) -> vec4<f32> {
  let warp = vec2<f32>(fbm4(uv * 0.55 + vec2<f32>(1.3, 2.7)), fbm4(uv * 0.55 - vec2<f32>(3.1, 1.9))) - 0.5;
  let d0 = fbm6(uv + warp * 0.55);
  let d1 = fbm4(uv + warp * 0.55 + sunStep);
  let dens = smoothstep(coverage, coverage + 0.30, d0);
  let thickness = clamp((d1 - d0) * 3.8 + 0.52, 0.0, 1.0);
  let silver = pow(sunCos, 5.0) * (1.0 - dens * 0.55) * smoothstep(0.1, 0.8, dens);
  var c = mix(shadowCol, litCol, clamp(1.0 - thickness * 0.85, 0.0, 1.0));
  c += vec3<f32>(1.4, 1.05, 0.65) * silver * 0.85;
  return vec4<f32>(c, dens);
}

@fragment
fn fsMain(in: VsOut) -> @location(0) vec4<f32> {
  let rd = normalize(
    sky.camFwd
    + sky.camRight * (in.ndc.x * sky.aspect * sky.tanHalfFov)
    + sky.camUp    * (in.ndc.y * sky.tanHalfFov)
  );
  let uScene = sky.scene;
  let uTime = sky.time;

  // 6: Interior (pure cinema-black showroom surround matching Cycles cutaway showcase)
  if (uScene > 5.5) {
    return vec4<f32>(0.002, 0.004, 0.008, 1.0);
  }

  if (uScene < 0.5) {
    let v = clamp(rd.y * 0.5 + 0.5, 0.0, 1.0);
    let bg = mix(vec3<f32>(0.025, 0.028, 0.035), vec3<f32>(0.082, 0.090, 0.108), smoothstep(0.22, 0.82, v));
    let vig = 1.0 - 0.24 * dot(in.ndc, in.ndc);
    return vec4<f32>(agx(bg * vig), 1.0);
  }

  if (uScene < 1.5) {
    let sunDir = normalize(vec3<f32>(-0.48, 0.36, 0.80));
    let y = clamp(rd.y, -0.2, 1.0);
    let zenith  = vec3<f32>(0.032, 0.118, 0.360);
    let midSky  = vec3<f32>(0.165, 0.385, 0.720);
    let horizon = vec3<f32>(1.020, 0.780, 0.520);
    var col = mix(horizon, midSky, smoothstep(-0.02, 0.24, y));
    col = mix(col, zenith, smoothstep(0.18, 0.80, y));
    let sunCos = max(dot(rd, sunDir), 0.0);
    col += vec3<f32>(1.05, 0.72, 0.40) * pow(sunCos, 5.0) * 0.48;
    col += vec3<f32>(1.15, 0.94, 0.72) * pow(sunCos, 56.0) * 1.25;
    col += vec3<f32>(4.2, 3.6, 2.8) * smoothstep(0.9986, 0.9996, sunCos);
    if (rd.y > 0.015) {
      let cuv = rd.xz / (rd.y + 0.14) * 0.78 + vec2<f32>(uTime * 0.004, -uTime * 0.002);
      let cl = sampleCloudPlane(cuv, normalize(sunDir.xz) * 0.18, 0.46, sunCos, vec3<f32>(1.28, 1.12, 0.94), vec3<f32>(0.28, 0.36, 0.52));
      col = mix(col, cl.rgb, cl.a * smoothstep(0.015, 0.22, rd.y) * 0.82);
    }
    let dirXZ = normalize(rd.xz + vec2<f32>(1e-6, 0.0));
    let mFar  = ridged4(dirXZ * 2.4 + vec2<f32>(1.3, 2.1)) * 0.140 + 0.022;
    let mMid  = ridged4(dirXZ * 3.9 + vec2<f32>(6.2, 3.1)) * 0.090 + 0.004;
    let mNear = ridged4(dirXZ * 6.4 + vec2<f32>(-3.9, 5.7)) * 0.048 - 0.010;
    let farCol  = mix(vec3<f32>(0.24, 0.34, 0.50), horizon * 0.78, 0.48 + 0.25 * pow(sunCos, 2.0));
    let midCol  = mix(vec3<f32>(0.14, 0.20, 0.30), horizon * 0.42, 0.32);
    let nearCol = vec3<f32>(0.075, 0.095, 0.125);
    if (rd.y < mFar)  { col = mix(farCol,  col, smoothstep(mFar  - 0.010, mFar,  rd.y)); }
    if (rd.y < mMid)  { col = mix(midCol,  col, smoothstep(mMid  - 0.008, mMid,  rd.y)); }
    if (rd.y < mNear) { col = mix(nearCol, col, smoothstep(mNear - 0.006, mNear, rd.y)); }
    let groundHaze = mix(vec3<f32>(0.42, 0.46, 0.52), horizon * 0.84, pow(sunCos, 2.0) * 0.55 + 0.25);
    col = mix(groundHaze, col, smoothstep(-0.08, 0.03, rd.y));
    return vec4<f32>(agx(col), 1.0);
  }

  if (uScene < 2.5) {
    let sunDir = normalize(vec3<f32>(-0.52, 0.28, 0.81));
    let y = rd.y;
    let warmHaze = vec3<f32>(1.120, 0.790, 0.480);
    var col = mix(vec3<f32>(0.045, 0.105, 0.210), warmHaze, smoothstep(-0.42, 0.01, y));
    col = mix(col, vec3<f32>(0.125, 0.345, 0.680), smoothstep(0.01, 0.32, y));
    col = mix(col, vec3<f32>(0.018, 0.072, 0.260), smoothstep(0.28, 0.86, y));
    let sunCos = max(dot(rd, sunDir), 0.0);
    col += vec3<f32>(1.15, 0.70, 0.34) * pow(sunCos, 4.5) * 0.58;
    col += vec3<f32>(1.25, 0.96, 0.68) * pow(sunCos, 44.0) * 1.45;
    col += vec3<f32>(4.8, 4.0, 3.0) * smoothstep(0.9985, 0.9996, sunCos);
    if (rd.y > 0.05) {
      let cuv = rd.xz / (rd.y + 0.22) * 0.62 + vec2<f32>(uTime * 0.009, uTime * 0.003);
      let wisps = smoothstep(0.50, 0.82, fbm4(vec2<f32>(cuv.x * 2.4, cuv.y * 0.65)));
      let wCol = mix(vec3<f32>(0.85, 0.90, 1.0), vec3<f32>(1.30, 1.05, 0.82), 0.4 + 0.6 * sunCos);
      col = mix(col, wCol, wisps * smoothstep(0.05, 0.28, rd.y) * 0.44);
    }
    if (rd.y < 0.03) {
      let downY = max(-rd.y, 0.032);
      let sStep = normalize(sunDir.xz) * 0.22;
      let uvLo = rd.xz / (downY + 0.06) * 0.65 + vec2<f32>(uTime * 0.025, -uTime * 0.012);
      let clLo = sampleCloudPlane(uvLo, sStep * 0.8, 0.36, sunCos, vec3<f32>(0.88, 0.78, 0.72), vec3<f32>(0.14, 0.20, 0.34));
      let uvHi = rd.xz / (downY + 0.14) * 1.05 + vec2<f32>(uTime * 0.048, -uTime * 0.022);
      let clHi = sampleCloudPlane(uvHi, sStep * 1.15, 0.41, sunCos, vec3<f32>(1.36, 1.16, 0.94), vec3<f32>(0.22, 0.30, 0.48));
      var cloudSea = mix(col, clLo.rgb, clLo.a * 0.88);
      cloudSea = mix(cloudSea, clHi.rgb, clHi.a * 0.94);
      let hGlow = mix(vec3<f32>(0.45, 0.56, 0.76), warmHaze * 0.95, 0.45 + 0.55 * pow(sunCos, 2.0));
      cloudSea = mix(cloudSea, hGlow, exp(-downY * 5.8) * 0.88);
      col = mix(col, cloudSea, smoothstep(0.02, -0.14, rd.y));
    }
    return vec4<f32>(agx(col), 1.0);
  }

  if (uScene < 3.5) {
    var col = mix(vec3<f32>(0.006, 0.032, 0.062), vec3<f32>(0.018, 0.125, 0.185), smoothstep(-0.45, 0.16, rd.y));
    col = mix(col, vec3<f32>(0.130, 0.520, 0.590), smoothstep(0.16, 0.76, rd.y));
    if (rd.y > 0.06) {
      let suv = rd.xz / (rd.y + 0.12) * 1.5;
      let w1 = noise2(suv * 2.6 + vec2<f32>(uTime * 0.22, -uTime * 0.14));
      let w2 = noise2(suv * 5.2 - vec2<f32>(uTime * 0.16, uTime * 0.24));
      let ripple = smoothstep(0.40, 0.76, w1 * 0.58 + w2 * 0.42);
      col += vec3<f32>(0.46, 0.94, 0.98) * ripple * smoothstep(0.24, 0.86, rd.y) * 0.82;
      col += vec3<f32>(0.70, 1.00, 0.98) * pow(max(dot(rd, normalize(vec3<f32>(-0.2, 0.95, 0.22))), 0.0), 12.0) * 0.92;
    }
    let rayDir = normalize(rd.xz + vec2<f32>(1e-6, 0.0));
    let r1 = noise2(rayDir * 3.8 + vec2<f32>(rd.y * 1.8 + uTime * 0.08, 1.3));
    let r2 = noise2(rayDir * 7.2 + vec2<f32>(rd.y * 2.6 - uTime * 0.06, 4.7));
    let shafts = pow(clamp(r1 * 0.58 + r2 * 0.42, 0.0, 1.0), 2.5);
    let rayMask = smoothstep(-0.20, 0.52, rd.y) * (1.0 - smoothstep(0.75, 0.98, rd.y));
    col += vec3<f32>(0.13, 0.50, 0.56) * shafts * rayMask * 0.62;
    let snow = starLayer(normalize(rd + vec3<f32>(0.0, -uTime * 0.012, 0.0)), 44.0, 0.985, 0.55);
    col += vec3<f32>(0.32, 0.72, 0.76) * length(snow) * 0.35;
    return vec4<f32>(agx(col), 1.0);
  }

  if (uScene > 4.5) {
    let sunDir = normalize(vec3<f32>(-0.46, 0.26, 0.85));
    let horizon = vec3<f32>(1.040, 0.820, 0.580);
    let seaMist = vec3<f32>(0.240, 0.420, 0.580);
    var col = mix(seaMist, horizon, smoothstep(-0.12, 0.015, rd.y));
    col = mix(col, vec3<f32>(0.140, 0.390, 0.720), smoothstep(0.015, 0.28, rd.y));
    col = mix(col, vec3<f32>(0.022, 0.105, 0.340), smoothstep(0.22, 0.82, rd.y));
    let sunCos = max(dot(rd, sunDir), 0.0);
    col += vec3<f32>(1.08, 0.76, 0.42) * pow(sunCos, 5.0) * 0.52;
    col += vec3<f32>(1.22, 0.98, 0.74) * pow(sunCos, 48.0) * 1.35;
    col += vec3<f32>(4.6, 3.9, 3.0) * smoothstep(0.9985, 0.9996, sunCos);
    if (rd.y > 0.018) {
      let cuv = rd.xz / (rd.y + 0.15) * 0.74 + vec2<f32>(uTime * 0.005, -uTime * 0.002);
      let cl = sampleCloudPlane(cuv, normalize(sunDir.xz) * 0.18, 0.48, sunCos, vec3<f32>(1.30, 1.15, 0.98), vec3<f32>(0.30, 0.42, 0.58));
      col = mix(col, cl.rgb, cl.a * smoothstep(0.018, 0.22, rd.y) * 0.78);
    }
    let rimHaze = mix(seaMist, horizon * 0.88, pow(sunCos, 2.0) * 0.65 + 0.22);
    col = mix(rimHaze, col, smoothstep(-0.08, 0.04, rd.y));
    return vec4<f32>(agx(col), 1.0);
  }

  // 4: Space
  var col = vec3<f32>(0.0020, 0.0032, 0.0075);
  let gDir = normalize(vec3<f32>(rd.x * 0.86 - rd.y * 0.50, rd.x * 0.50 + rd.y * 0.86, rd.z));
  let galBand = exp(-abs(gDir.y) * 3.0);
  let nebUV = gDir.xz * 2.2 + vec2<f32>(gDir.y * 1.4, -gDir.y * 1.1);
  let n1 = fbm4(nebUV * 1.3 + vec2<f32>(2.1, -1.3));
  let n2 = fbm4(nebUV * 2.6 - vec2<f32>(4.5, 2.7));
  let dust = smoothstep(0.30, 0.78, n1 * 0.62 + n2 * 0.38);
  col += mix(vec3<f32>(0.016, 0.042, 0.105), vec3<f32>(0.085, 0.036, 0.095), n2) * dust * galBand * 1.05;
  col += vec3<f32>(0.022, 0.068, 0.085) * smoothstep(0.46, 0.82, n2) * galBand * 0.72;
  col += starLayer(rd,  64.0, 0.966, 2.9);
  col += starLayer(rd, 128.0, 0.974, 1.7);
  col += starLayer(rd, 224.0, 0.980, 0.95);
  let sunDir = normalize(vec3<f32>(-0.48, 0.56, 0.67));
  let sc = max(dot(rd, sunDir), 0.0);
  col += vec3<f32>(1.0, 0.90, 0.76) * pow(sc, 28.0) * 0.38;
  col += vec3<f32>(3.0, 2.8, 2.4) * smoothstep(0.9992, 0.99985, sc);

  let planetCenter = vec3<f32>(0.14, -1.78, -1.42);
  let planetR = 1.62;
  let b = dot(planetCenter, rd);
  let c = dot(planetCenter, planetCenter) - planetR * planetR;
  let disc = b * b - c;
  if (disc > 0.0 && b > 0.0) {
    let hitP = rd * (b - sqrt(disc));
    let pN = normalize(hitP - planetCenter);
    let ndl = dot(pN, sunDir);
    let day = smoothstep(-0.08, 0.22, ndl);
    let puv = vec2<f32>(pN.x * 2.6 + pN.z * 1.2, pN.y * 3.6 - pN.z * 1.4);
    let cw = vec2<f32>(fbm4(puv * 1.4 + vec2<f32>(3.1, -1.7)), fbm4(puv * 1.4 - vec2<f32>(2.2, 4.1))) - 0.5;
    let landVal = fbm6(puv * 1.65 + vec2<f32>(1.2, 0.4));
    let land = smoothstep(0.48, 0.56, landVal);
    let mtn = smoothstep(0.58, 0.74, landVal);
    let clouds = smoothstep(0.44, 0.70, fbm6(puv * 2.4 + cw * 0.85 + vec2<f32>(uTime * 0.003, -0.8)));
    var ocean = vec3<f32>(0.018, 0.068, 0.195);
    let glint = pow(max(dot(pN, normalize(sunDir - rd)), 0.0), 42.0) * (1.0 - land) * (1.0 - clouds * 0.85) * max(ndl, 0.0);
    ocean += vec3<f32>(0.95, 0.85, 0.68) * glint * 0.65;
    let terrain = mix(vec3<f32>(0.095, 0.145, 0.088), vec3<f32>(0.24, 0.20, 0.14), mtn);
    var surf = mix(ocean, terrain, land);
    surf = mix(surf, vec3<f32>(0.86, 0.90, 0.96), clouds * 0.78);
    let nightMask = smoothstep(0.06, -0.18, ndl) * land * (1.0 - clouds * 0.7);
    let cities = smoothstep(0.68, 0.84, fbm4(puv * 9.5)) * smoothstep(0.62, 0.88, noise2(puv * 28.0));
    let nightCol = vec3<f32>(0.003, 0.008, 0.020) + vec3<f32>(1.15, 0.72, 0.30) * cities * nightMask * 0.65;
    let fres = pow(1.0 - max(dot(pN, -rd), 0.0), 3.6);
    let term = exp(-abs(ndl) * 8.5);
    let atmoRim = mix(vec3<f32>(0.16, 0.50, 1.12), vec3<f32>(1.05, 0.45, 0.18), term * 0.45) * fres * (0.22 + 1.45 * smoothstep(-0.20, 0.35, ndl));
    col = mix(nightCol, surf * (0.28 + 1.18 * max(ndl, 0.0)), day) + atmoRim;
  } else {
    let closest = length(planetCenter - rd * max(b, 0.0));
    let halo = exp(-max(0.0, closest - planetR) * 15.0);
    let limbDir = normalize(rd * max(b, 0.0) - planetCenter);
    col += vec3<f32>(0.15, 0.50, 1.08) * halo * (0.10 + smoothstep(-0.35, 0.55, dot(limbDir, sunDir))) * 0.78;
  }
  return vec4<f32>(agx(col), 1.0);
}
`;

const TERRAIN_WGSL = `
const SHADOW_TEXEL: f32 = 1.0 / 1024.0;

struct FrameUni {
  vp: mat4x4<f32>,
  lightVP: mat4x4<f32>,
  camPos: vec3<f32>,
  scene: f32,
  teamCol: vec3<f32>,
  time: f32,
  hasTeamEmi: f32,
  hasShadow: f32,
  shadowR: f32,
  showGrid: f32,
};

@group(0) @binding(0) var<uniform> frame: FrameUni;
@group(0) @binding(2) var shadowTex: texture_depth_2d;
@group(0) @binding(3) var shadowSamp: sampler_comparison;
@group(0) @binding(4) var noiseTex: texture_2d<f32>;
@group(0) @binding(5) var noiseSamp: sampler;

struct VsIn {
  @location(0) pos: vec3<f32>,
  @location(1) norm: vec3<f32>,
  @location(2) uv: vec2<f32>,
};

struct VsOut {
  @builtin(position) clipPos: vec4<f32>,
  @location(0) worldPos: vec3<f32>,
  @location(1) norm: vec3<f32>,
  @location(2) lightPos: vec4<f32>,
  @location(3) waveHeight: f32,
};

fn addGerstner(
  xz: vec2<f32>, dir: vec2<f32>, amp: f32, freq: f32, speed: f32, steep: f32, t: f32,
  disp: ptr<function, vec3<f32>>, tang: ptr<function, vec3<f32>>, bitang: ptr<function, vec3<f32>>
) {
  let ph = dot(dir, xz) * freq + t * speed;
  let s = sin(ph);
  let c = cos(ph);
  let q = min(steep / max(freq * amp, 0.001), 0.45 / max(freq * amp, 0.001));
  (*disp).x += q * amp * dir.x * c;
  (*disp).y += amp * s;
  (*disp).z += q * amp * dir.y * c;
  let wa = freq * amp;
  *tang   += vec3<f32>(-q * dir.x * dir.x * wa * s, dir.x * wa * c, -q * dir.x * dir.y * wa * s);
  *bitang += vec3<f32>(-q * dir.x * dir.y * wa * s, dir.y * wa * c, -q * dir.y * dir.y * wa * s);
}

@vertex
fn vsMain(in: VsIn) -> VsOut {
  var pos = in.pos;
  var norm = in.norm;
  var waveH = 0.0;
  if (frame.scene > 4.5) {
    let r = length(in.pos.xz);
    let mask = smoothstep(1.3, 4.6, r) * (1.0 - smoothstep(40.0, 72.0, r));
    var disp = vec3<f32>(0.0);
    var tang = vec3<f32>(1.0, 0.0, 0.0);
    var bitang = vec3<f32>(0.0, 0.0, 1.0);
    addGerstner(in.pos.xz, normalize(vec2<f32>( 0.86,  0.51)), 0.32 * mask, 0.28, 1.35, 0.34, frame.time, &disp, &tang, &bitang);
    addGerstner(in.pos.xz, normalize(vec2<f32>(-0.42,  0.91)), 0.21 * mask, 0.44, 1.65, 0.28, frame.time, &disp, &tang, &bitang);
    addGerstner(in.pos.xz, normalize(vec2<f32>( 0.32, -0.95)), 0.12 * mask, 0.78, 2.05, 0.22, frame.time, &disp, &tang, &bitang);
    addGerstner(in.pos.xz, normalize(vec2<f32>(-0.92, -0.39)), 0.07 * mask, 1.25, 2.45, 0.18, frame.time, &disp, &tang, &bitang);
    pos += disp;
    norm = normalize(cross(bitang, tang));
    waveH = disp.y;
  }
  var out: VsOut;
  out.worldPos = pos;
  out.norm = norm;
  out.waveHeight = waveH;
  out.lightPos = frame.lightVP * vec4<f32>(pos, 1.0);
  out.clipPos = frame.vp * vec4<f32>(pos, 1.0);
  return out;
}

${AGX_WGSL}

fn noise2(p: vec2<f32>) -> f32 { return textureSampleLevel(noiseTex, noiseSamp, p * 0.0625, 0.0).r; }
fn fbm(p: vec2<f32>) -> f32 { return textureSampleLevel(noiseTex, noiseSamp, p * 0.0625, 0.0).b; }

fn sampleTerrainShadow(lightPos: vec4<f32>, N: vec3<f32>, L: vec3<f32>) -> f32 {
  if (frame.hasShadow < 0.5) { return 1.0; }
  let ndc = lightPos.xyz / max(lightPos.w, 1e-5);
  let uv = vec2<f32>(ndc.x * 0.5 + 0.5, 0.5 - ndc.y * 0.5);
  if (uv.x <= 0.002 || uv.x >= 0.998 || uv.y <= 0.002 || uv.y >= 0.998 || ndc.z <= 0.0 || ndc.z >= 1.0) {
    return 1.0;
  }
  let NoL = clamp(dot(N, L), 0.0, 1.0);
  let bias = max(0.0040 * (1.0 - NoL), 0.0014);
  let z = ndc.z - bias;
  let r = SHADOW_TEXEL * 1.4;
  var v = 0.0;
  v += textureSampleCompareLevel(shadowTex, shadowSamp, uv + vec2<f32>(-0.942, -0.399) * r, z);
  v += textureSampleCompareLevel(shadowTex, shadowSamp, uv + vec2<f32>( 0.945, -0.768) * r, z);
  v += textureSampleCompareLevel(shadowTex, shadowSamp, uv + vec2<f32>(-0.094,  0.929) * r, z);
  v += textureSampleCompareLevel(shadowTex, shadowSamp, uv + vec2<f32>( 0.344,  0.293) * r, z);
  return v * 0.25;
}

fn causticLayer(p: vec2<f32>, t: f32) -> f32 {
  let q1 = p * 0.66 + vec2<f32>(t * 0.24, -t * 0.16);
  let q2 = p * 0.84 - vec2<f32>(t * 0.18, t * 0.26);
  let w1 = abs(noise2(q1 + vec2<f32>(noise2(q2), noise2(q1 * 1.35))) - 0.5);
  let w2 = abs(noise2(q2 * 1.45 - vec2<f32>(noise2(q1), noise2(q2 * 0.92))) - 0.5);
  return pow(clamp(1.0 - min(w1, w2) * 5.2, 0.0, 1.0), 2.8);
}

fn oceanWaveGrad(xz: vec2<f32>, t: f32, distCam: f32) -> vec2<f32> {
  var grad = vec2<f32>(0.0);
  var p = xz;
  var freq = 1.65;
  var amp = 0.068;
  var spd = 1.45;
  let rot = mat2x2<f32>(vec2<f32>(0.7374, -0.6755), vec2<f32>(0.6755, 0.7374));
  var dir = vec2<f32>(0.84, 0.54);
  for (var i = 0; i < 5; i++) {
    let aa = exp(-distCam * freq * 0.011);
    let phase = dot(p, dir) * freq + t * spd;
    let s = sin(phase);
    let c = cos(phase);
    let w = 0.55 + 0.45 * (s * 0.5 + 0.5);
    grad += dir * (w * c * freq * amp * aa);
    p += dir * (-s * amp * 0.85);
    dir = rot * dir;
    freq *= 1.52;
    amp *= 0.68;
    spd *= 1.18;
  }
  return grad;
}

@fragment
fn fsMain(in: VsOut) -> @location(0) vec4<f32> {
  let geomN = normalize(in.norm);
  let V = normalize(frame.camPos - in.worldPos);
  let distCam = length(frame.camPos - in.worldPos);
  let radXZ = length(in.worldPos.xz);
  let uScene = frame.scene;
  let uTime = frame.time;

  if (uScene < 1.5) {
    let sunDir = normalize(vec3<f32>(-0.48, 0.44, 0.76));
    let xz = in.worldPos.xz;
    let macroN = fbm(xz * 0.16);
    let detail = fbm(xz * 1.35);
    let grit = noise2(xz * 7.5);
    let bumpFade = 1.0 - smoothstep(10.0, 38.0, distCam);
    let eps = 0.08;
    let h0 = detail * 0.75 + grit * 0.25;
    let hx = fbm((xz + vec2<f32>(eps, 0.0)) * 1.35) * 0.75 + noise2((xz + vec2<f32>(eps, 0.0)) * 7.5) * 0.25;
    let hz = fbm((xz + vec2<f32>(0.0, eps)) * 1.35) * 0.75 + noise2((xz + vec2<f32>(0.0, eps)) * 7.5) * 0.25;
    let bumpAmp = mix(0.28, 0.52, 1.0 - geomN.y) * bumpFade;
    let N = normalize(geomN + vec3<f32>((h0 - hx) * bumpAmp, 0.0, (h0 - hz) * bumpAmp));

    let strata = sin(in.worldPos.y * 5.2 + macroN * 3.8) * 0.5 + 0.5;
    let basalt   = mix(vec3<f32>(0.055, 0.060, 0.072), vec3<f32>(0.110, 0.112, 0.122), strata);
    let scree    = vec3<f32>(0.145, 0.128, 0.105);
    let dryGrass = vec3<f32>(0.135, 0.138, 0.076);
    let moss     = vec3<f32>(0.068, 0.108, 0.055);
    let padEarth = vec3<f32>(0.092, 0.086, 0.078);

    let slope = clamp(geomN.y, 0.0, 1.0);
    var alb = mix(basalt, scree, smoothstep(0.60, 0.82, slope));
    let vegCol = mix(moss, dryGrass, smoothstep(0.32, 0.72, macroN));
    let vegMask = smoothstep(0.78, 0.94, slope) * smoothstep(0.30, 0.65, macroN);
    alb = mix(alb, vegCol, vegMask * 0.82);
    alb = mix(alb, padEarth, (1.0 - smoothstep(2.4, 5.2, radXZ)) * 0.75);
    alb *= 0.80 + 0.36 * detail + 0.08 * grit;

    let rr = radXZ / max(frame.shadowR, 0.95);
    let contact = 1.0 - 0.38 * exp(-rr * rr * 1.45);
    let sh = sampleTerrainShadow(in.lightPos, geomN, normalize(vec3<f32>(-5.5, 8.8, 8.2) - in.worldPos));
    let keyVis = mix(0.24, 1.0, sh) * contact;
    let NoL = max(dot(N, sunDir), 0.0);
    let spec = pow(max(dot(N, normalize(V + sunDir)), 0.0), 22.0) * 0.09 * keyVis * (1.0 - vegMask * 0.7);
    let skyAmb = mix(vec3<f32>(0.045, 0.052, 0.068), vec3<f32>(0.195, 0.310, 0.520), slope);
    let sunCol = vec3<f32>(1.65, 1.40, 1.08);
    var col = alb * (skyAmb * (0.50 + 0.50 * contact) + sunCol * NoL * 1.25 * keyVis) + sunCol * spec;

    let fog = clamp(1.0 - exp(-distCam * distCam * 0.00042), 0.0, 1.0);
    let rimBlend = smoothstep(46.0, 75.0, radXZ);
    let sunAmt = pow(max(dot(-V, sunDir), 0.0), 2.0);
    let fogCol = mix(vec3<f32>(0.42, 0.46, 0.52), vec3<f32>(1.02, 0.78, 0.52) * 0.84, sunAmt * 0.55 + 0.25);
    col = mix(col, fogCol, max(fog, rimBlend));
    return vec4<f32>(agx(col), 1.0);
  }

  if (uScene > 4.5) {
    let sunDir = normalize(vec3<f32>(-0.46, 0.26, 0.85));
    let xz = in.worldPos.xz;
    let t = uTime;
    let wGrad = oceanWaveGrad(xz, t, distCam);
    let N = normalize(geomN + vec3<f32>(-wGrad.x, 0.0, -wGrad.y));
    let NoV = max(dot(N, V), 0.001);
    var R = reflect(-V, N);
    R.y = max(R.y, 0.012);
    let fresnel = 0.02 + 0.98 * pow(1.0 - NoV, 5.0);

    let sunRefl = max(dot(R, sunDir), 0.0);
    var skyRefl = mix(vec3<f32>(0.76, 0.68, 0.58), vec3<f32>(0.09, 0.30, 0.65), smoothstep(0.0, 0.34, R.y));
    skyRefl = mix(skyRefl, vec3<f32>(0.022, 0.105, 0.340), smoothstep(0.28, 0.85, R.y));
    skyRefl += vec3<f32>(1.20, 0.84, 0.48) * pow(sunRefl, 7.0) * 0.68;

    let crestNorm = clamp(in.waveHeight * 2.1 + 0.38, 0.0, 1.0);
    let backLight = pow(clamp(dot(V, -sunDir + N * 0.42), 0.0, 1.0), 3.0);
    var waterBody = mix(vec3<f32>(0.003, 0.020, 0.046), vec3<f32>(0.008, 0.054, 0.094), crestNorm);
    waterBody += vec3<f32>(0.022, 0.285, 0.295) * smoothstep(0.32, 0.95, crestNorm) * (0.28 + 1.15 * backLight);

    let rr = radXZ / max(frame.shadowR, 1.0);
    let contact = 1.0 - 0.40 * exp(-rr * rr * 1.35);
    let sh = sampleTerrainShadow(in.lightPos, geomN, normalize(vec3<f32>(-5.5, 8.8, 8.2) - in.worldPos));
    let vis = mix(0.26, 1.0, sh) * contact;

    let NoH = max(dot(N, normalize(V + sunDir)), 0.0);
    let nearFade = 1.0 - smoothstep(14.0, 56.0, distCam);
    let glitter = vec3<f32>(1.35, 1.10, 0.84) * (pow(NoH, 520.0) * 9.5 * nearFade + pow(NoH, 36.0) * 0.55) * vis;
    var col = mix(waterBody * (0.46 + 0.54 * vis), skyRefl * (0.70 + 0.30 * vis), fresnel) + glitter;

    let fFine = fbm(xz * 5.2 + vec2<f32>(t * 0.28, -t * 0.22));
    let fMicro = noise2(xz * 14.5 - vec2<f32>(t * 0.40, t * 0.32));
    let lace = smoothstep(0.46, 0.78, fFine * 0.65 + fMicro * 0.35);
    let wakeRing = exp(-pow((radXZ - frame.shadowR * 0.76) / 0.58, 2.0));
    let hullFoam = smoothstep(0.36, 0.76, lace * wakeRing * 1.55) * 0.46;
    let crestFoam = smoothstep(0.64, 0.95, crestNorm) * smoothstep(0.48, 0.80, fFine * 0.7 + fMicro * 0.3) * nearFade * 0.48;
    let foamCol = mix(vec3<f32>(0.56, 0.70, 0.82), vec3<f32>(1.10, 1.05, 0.96), 0.45 + 0.55 * vis);
    col = mix(col, foamCol, clamp(hullFoam + crestFoam, 0.0, 0.76));

    let fog = clamp(1.0 - exp(-distCam * distCam * 0.00034), 0.0, 1.0);
    let rimBlend = smoothstep(46.0, 75.0, radXZ);
    let sunAmt = pow(max(dot(-V, sunDir), 0.0), 2.0);
    let fogCol = mix(vec3<f32>(0.240, 0.420, 0.580), vec3<f32>(1.040, 0.820, 0.580) * 0.88, sunAmt * 0.65 + 0.22);
    col = mix(col, fogCol, max(fog, rimBlend));
    return vec4<f32>(agx(col), 1.0);
  }

  // 3: Seabed
  let lightDir = normalize(vec3<f32>(-0.22, 0.94, 0.24));
  let xz = in.worldPos.xz;
  let macroN = fbm(xz * 0.18);
  let micro = fbm(xz * 2.0);
  let ripplePhase = xz.x * 2.8 + xz.y * 1.2 + macroN * 4.8;
  let ripples = sin(ripplePhase) * 0.5 + 0.5;
  let bumpFade = 1.0 - smoothstep(8.0, 32.0, distCam);
  let ripGrad = cos(ripplePhase) * 0.22 * bumpFade * smoothstep(0.65, 0.92, geomN.y);
  let N = normalize(geomN + vec3<f32>(ripGrad * 0.9, 0.0, ripGrad * 0.4));

  let sand = vec3<f32>(0.145, 0.172, 0.155) * (0.86 + 0.22 * ripples + 0.14 * micro);
  let reef = vec3<f32>(0.045, 0.072, 0.088) * (0.78 + 0.36 * micro);
  let slope = clamp(geomN.y, 0.0, 1.0);
  let alb = mix(reef, sand, smoothstep(0.66, 0.88, slope));

  let rr = radXZ / max(frame.shadowR, 1.0);
  let contact = 1.0 - 0.42 * exp(-rr * rr * 1.35);
  let sh = sampleTerrainShadow(in.lightPos, geomN, normalize(vec3<f32>(-5.5, 8.8, 8.2) - in.worldPos));
  let vis = mix(0.32, 1.0, sh) * contact;
  var col = alb * (vec3<f32>(0.036, 0.145, 0.195) * (0.55 + 0.45 * contact) + vec3<f32>(0.45, 0.92, 0.96) * max(dot(N, lightDir), 0.0) * 0.95 * vis);

  let cMask = smoothstep(0.42, 0.90, slope) * exp(-radXZ * 0.042) * vis;
  let cR = causticLayer(xz + vec2<f32>(0.04, 0.0), uTime);
  let cG = causticLayer(xz, uTime);
  let cB = causticLayer(xz - vec2<f32>(0.04, 0.02), uTime);
  col += vec3<f32>(cR * 0.18, cG * 0.66, cB * 0.74) * cMask * 1.15;

  let fog = clamp(1.0 - exp(-distCam * 0.036), 0.0, 1.0);
  let rimBlend = smoothstep(46.0, 75.0, radXZ);
  col = mix(col, vec3<f32>(0.014, 0.088, 0.135), max(fog, rimBlend));
  return vec4<f32>(agx(col), 1.0);
}
`;

const LINE_WGSL = `
struct LineUni {
  vp: mat4x4<f32>,
};
@group(0) @binding(0) var<uniform> lineUni: LineUni;

struct VsOut {
  @builtin(position) pos: vec4<f32>,
  @location(0) col: vec3<f32>,
};

@vertex
fn vsMain(@location(0) pos: vec3<f32>, @location(1) col: vec3<f32>) -> VsOut {
  var out: VsOut;
  out.pos = lineUni.vp * vec4<f32>(pos, 1.0);
  out.col = col;
  return out;
}

@fragment
fn fsMain(in: VsOut) -> @location(0) vec4<f32> {
  return vec4<f32>(in.col, 1.0);
}
`;

// ============================================================================
// Shared WebGPU Device & Pipeline Singleton (zero duplicate compilation across widgets)
// ============================================================================

interface SharedWebGpuCore {
  device: GpuAny;
  format: string;
  frameBgl: GpuAny;
  drawBgl: GpuAny;
  matBgl: GpuAny;
  shadowBgl: GpuAny;
  skyBgl: GpuAny;
  lineBgl: GpuAny;
  modelOpaqueCullPipe: GpuAny;
  modelOpaqueDoublePipe: GpuAny;
  modelBlendCullPipe: GpuAny;
  modelBlendDoublePipe: GpuAny;
  shadowPipe: GpuAny;
  terrainPipe: GpuAny;
  skyPipe: GpuAny;
  linePipe: GpuAny;
  noiseTex: GpuAny;
  noiseView: GpuAny;
  whiteTex: GpuAny;
  whiteView: GpuAny;
  normalTex: GpuAny;
  normalView: GpuAny;
  blackTex: GpuAny;
  blackView: GpuAny;
  repeatAnisoSamp: GpuAny;
  clampAnisoSamp: GpuAny;
  linearRepeatSamp: GpuAny;
  shadowCompSamp: GpuAny;
  mips: MipGenerator;
  ensureDummySkin: (vertCount: number) => GpuAny;
}

let sharedCorePromise: Promise<SharedWebGpuCore | null> | null = null;

function createSolidGpuTex(device: GpuAny, rgba: [number, number, number, number]): { tex: GpuAny; view: GpuAny } {
  const tex = device.createTexture({
    size: [1, 1, 1],
    format: 'rgba8unorm',
    usage: GPUTextureUsageFlags.TEXTURE_BINDING | GPUTextureUsageFlags.COPY_DST,
  });
  device.queue.writeTexture({ texture: tex }, new Uint8Array(rgba), { bytesPerRow: 4 }, [1, 1, 1]);
  return { tex, view: tex.createView() };
}

async function getSharedWebGpuCore(): Promise<SharedWebGpuCore | null> {
  if (sharedCorePromise) return sharedCorePromise;
  sharedCorePromise = (async () => {
    try {
      const nav = (typeof navigator !== 'undefined' ? navigator : undefined) as GpuAny;
      if (!nav?.gpu) return null;
      const adapter = await nav.gpu.requestAdapter({ powerPreference: 'high-performance' });
      if (!adapter) return null;
      const device = await adapter.requestDevice();
      device.lost?.then(() => { sharedCorePromise = null; });
      const format: string = nav.gpu.getPreferredCanvasFormat();

      const shadowMod = device.createShaderModule({ code: SHADOW_WGSL });
      const modelMod = device.createShaderModule({ code: MODEL_WGSL });
      const skyMod = device.createShaderModule({ code: SKY_WGSL });
      const terrainMod = device.createShaderModule({ code: TERRAIN_WGSL });
      const lineMod = device.createShaderModule({ code: LINE_WGSL });

      const frameBgl = device.createBindGroupLayout({
        entries: [
          { binding: 0, visibility: GPUShaderStageFlags.VERTEX | GPUShaderStageFlags.FRAGMENT, buffer: { type: 'uniform' } },
          { binding: 1, visibility: GPUShaderStageFlags.VERTEX, buffer: { type: 'uniform' } },
          { binding: 2, visibility: GPUShaderStageFlags.FRAGMENT, texture: { sampleType: 'depth' } },
          { binding: 3, visibility: GPUShaderStageFlags.FRAGMENT, sampler: { type: 'comparison' } },
          { binding: 4, visibility: GPUShaderStageFlags.FRAGMENT, texture: { sampleType: 'float' } },
          { binding: 5, visibility: GPUShaderStageFlags.FRAGMENT, sampler: { type: 'filtering' } },
          { binding: 6, visibility: GPUShaderStageFlags.FRAGMENT, texture: { sampleType: 'float' } },
          { binding: 7, visibility: GPUShaderStageFlags.FRAGMENT, sampler: { type: 'filtering' } },
          { binding: 8, visibility: GPUShaderStageFlags.FRAGMENT, buffer: { type: 'uniform' } },
        ],
      });

      const drawBgl = device.createBindGroupLayout({
        entries: [
          { binding: 0, visibility: GPUShaderStageFlags.VERTEX | GPUShaderStageFlags.FRAGMENT, buffer: { type: 'uniform', hasDynamicOffset: true } },
        ],
      });

      const matBgl = device.createBindGroupLayout({
        entries: [
          { binding: 0, visibility: GPUShaderStageFlags.FRAGMENT, texture: { sampleType: 'float' } },
          { binding: 1, visibility: GPUShaderStageFlags.FRAGMENT, texture: { sampleType: 'float' } },
          { binding: 2, visibility: GPUShaderStageFlags.FRAGMENT, texture: { sampleType: 'float' } },
          { binding: 3, visibility: GPUShaderStageFlags.FRAGMENT, texture: { sampleType: 'float' } },
          { binding: 4, visibility: GPUShaderStageFlags.FRAGMENT, sampler: { type: 'filtering' } },
        ],
      });

      const shadowBgl = device.createBindGroupLayout({
        entries: [
          { binding: 0, visibility: GPUShaderStageFlags.VERTEX, buffer: { type: 'uniform', hasDynamicOffset: true } },
          { binding: 1, visibility: GPUShaderStageFlags.VERTEX, buffer: { type: 'uniform' } },
        ],
      });

      const skyBgl = device.createBindGroupLayout({
        entries: [
          { binding: 0, visibility: GPUShaderStageFlags.FRAGMENT, buffer: { type: 'uniform' } },
          { binding: 1, visibility: GPUShaderStageFlags.FRAGMENT, texture: { sampleType: 'float' } },
          { binding: 2, visibility: GPUShaderStageFlags.FRAGMENT, sampler: { type: 'filtering' } },
        ],
      });

      const lineBgl = device.createBindGroupLayout({
        entries: [
          { binding: 0, visibility: GPUShaderStageFlags.VERTEX, buffer: { type: 'uniform' } },
        ],
      });

      const modelVertBuffers = [
        {
          arrayStride: 48,
          attributes: [
            { shaderLocation: 0, offset: 0, format: 'float32x3' },
            { shaderLocation: 1, offset: 12, format: 'float32x3' },
            { shaderLocation: 2, offset: 24, format: 'float32x4' },
            { shaderLocation: 3, offset: 40, format: 'float32x2' },
          ],
        },
        {
          arrayStride: 32,
          attributes: [
            { shaderLocation: 4, offset: 0, format: 'float32x4' },
            { shaderLocation: 5, offset: 16, format: 'float32x4' },
          ],
        },
      ];

      const modelLayout = device.createPipelineLayout({ bindGroupLayouts: [frameBgl, drawBgl, matBgl] });

      const makeModelPipe = (cullMode: 'none' | 'back', blend: boolean) =>
        device.createRenderPipeline({
          layout: modelLayout,
          vertex: { module: modelMod, entryPoint: 'vsMain', buffers: modelVertBuffers },
          fragment: {
            module: modelMod,
            entryPoint: 'fsMain',
            targets: [{
              format,
              ...(blend ? {
                blend: {
                  color: { srcFactor: 'src-alpha', dstFactor: 'one-minus-src-alpha', operation: 'add' },
                  alpha: { srcFactor: 'one', dstFactor: 'one-minus-src-alpha', operation: 'add' },
                },
              } : {}),
            }],
          },
          primitive: { topology: 'triangle-list', cullMode },
          depthStencil: { format: 'depth24plus', depthWriteEnabled: !blend, depthCompare: 'less' },
          multisample: { count: MSAA_SAMPLES },
        });

      const shadowPipe = device.createRenderPipeline({
        layout: device.createPipelineLayout({ bindGroupLayouts: [shadowBgl] }),
        vertex: {
          module: shadowMod,
          entryPoint: 'vsMain',
          buffers: [
            { arrayStride: 48, attributes: [{ shaderLocation: 0, offset: 0, format: 'float32x3' }] },
            {
              arrayStride: 32,
              attributes: [
                { shaderLocation: 4, offset: 0, format: 'float32x4' },
                { shaderLocation: 5, offset: 16, format: 'float32x4' },
              ],
            },
          ],
        },
        primitive: { topology: 'triangle-list', cullMode: 'none' },
        depthStencil: { format: 'depth32float', depthWriteEnabled: true, depthCompare: 'less-equal' },
      });

      const terrainPipe = device.createRenderPipeline({
        layout: device.createPipelineLayout({ bindGroupLayouts: [frameBgl] }),
        vertex: {
          module: terrainMod,
          entryPoint: 'vsMain',
          buffers: [{
            arrayStride: 32,
            attributes: [
              { shaderLocation: 0, offset: 0, format: 'float32x3' },
              { shaderLocation: 1, offset: 12, format: 'float32x3' },
              { shaderLocation: 2, offset: 24, format: 'float32x2' },
            ],
          }],
        },
        fragment: { module: terrainMod, entryPoint: 'fsMain', targets: [{ format }] },
        primitive: { topology: 'triangle-list', cullMode: 'none' },
        depthStencil: { format: 'depth24plus', depthWriteEnabled: true, depthCompare: 'less' },
        multisample: { count: MSAA_SAMPLES },
      });

      const skyPipe = device.createRenderPipeline({
        layout: device.createPipelineLayout({ bindGroupLayouts: [skyBgl] }),
        vertex: { module: skyMod, entryPoint: 'vsMain' },
        fragment: { module: skyMod, entryPoint: 'fsMain', targets: [{ format }] },
        primitive: { topology: 'triangle-list', cullMode: 'none' },
        depthStencil: { format: 'depth24plus', depthWriteEnabled: false, depthCompare: 'less-equal' },
        multisample: { count: MSAA_SAMPLES },
      });

      const linePipe = device.createRenderPipeline({
        layout: device.createPipelineLayout({ bindGroupLayouts: [lineBgl] }),
        vertex: {
          module: lineMod,
          entryPoint: 'vsMain',
          buffers: [{
            arrayStride: 24,
            attributes: [
              { shaderLocation: 0, offset: 0, format: 'float32x3' },
              { shaderLocation: 1, offset: 12, format: 'float32x3' },
            ],
          }],
        },
        fragment: { module: lineMod, entryPoint: 'fsMain', targets: [{ format }] },
        primitive: { topology: 'line-list' },
        depthStencil: { format: 'depth24plus', depthWriteEnabled: false, depthCompare: 'always' },
        multisample: { count: MSAA_SAMPLES },
      });

      // Upload shared 256x256 RGBA8 noise LUT
      const noiseTex = device.createTexture({
        size: [NOISE_LUT_SIZE, NOISE_LUT_SIZE, 1],
        format: 'rgba8unorm',
        usage: GPUTextureUsageFlags.TEXTURE_BINDING | GPUTextureUsageFlags.COPY_DST,
      });
      device.queue.writeTexture(
        { texture: noiseTex },
        getNoiseLutData(),
        { bytesPerRow: NOISE_LUT_SIZE * 4 },
        [NOISE_LUT_SIZE, NOISE_LUT_SIZE, 1],
      );

      const white = createSolidGpuTex(device, [255, 255, 255, 255]);
      const normal = createSolidGpuTex(device, [128, 128, 255, 255]);
      const black = createSolidGpuTex(device, [0, 0, 0, 255]);

      let sharedDummySkinCap = 0;
      let sharedDummySkinVbo: GpuAny = null;
      const ensureDummySkin = (vertCount: number): GpuAny => {
        const needed = Math.max(64, vertCount);
        if (sharedDummySkinVbo && needed <= sharedDummySkinCap) return sharedDummySkinVbo;
        const nextCap = Math.max(needed, sharedDummySkinCap * 2, 4096);
        sharedDummySkinVbo?.destroy();
        const fill = new Float32Array(nextCap * 8);
        for (let i = 4; i < fill.length; i += 8) fill[i] = 1;
        sharedDummySkinVbo = device.createBuffer({
          size: fill.byteLength,
          usage: GPUBufferUsageFlags.VERTEX | GPUBufferUsageFlags.COPY_DST,
        });
        device.queue.writeBuffer(sharedDummySkinVbo, 0, fill);
        sharedDummySkinCap = nextCap;
        return sharedDummySkinVbo;
      };

      return {
        device,
        format,
        frameBgl,
        drawBgl,
        matBgl,
        shadowBgl,
        skyBgl,
        lineBgl,
        modelOpaqueCullPipe: makeModelPipe('back', false),
        modelOpaqueDoublePipe: makeModelPipe('none', false),
        modelBlendCullPipe: makeModelPipe('back', true),
        modelBlendDoublePipe: makeModelPipe('none', true),
        shadowPipe,
        terrainPipe,
        skyPipe,
        linePipe,
        noiseTex,
        noiseView: noiseTex.createView(),
        whiteTex: white.tex,
        whiteView: white.view,
        normalTex: normal.tex,
        normalView: normal.view,
        blackTex: black.tex,
        blackView: black.view,
        repeatAnisoSamp: device.createSampler({ addressModeU: 'repeat', addressModeV: 'repeat', magFilter: 'linear', minFilter: 'linear', mipmapFilter: 'linear', maxAnisotropy: 16 }),
        clampAnisoSamp: device.createSampler({ addressModeU: 'clamp-to-edge', addressModeV: 'clamp-to-edge', magFilter: 'linear', minFilter: 'linear', mipmapFilter: 'linear', maxAnisotropy: 16 }),
        linearRepeatSamp: device.createSampler({ addressModeU: 'repeat', addressModeV: 'repeat', magFilter: 'linear', minFilter: 'linear' }),
        shadowCompSamp: device.createSampler({ compare: 'less-equal', magFilter: 'linear', minFilter: 'linear' }),
        mips: createMipGenerator(device),
        ensureDummySkin,
      };
    } catch {
      return null;
    }
  })();
  return sharedCorePromise;
}

/**
 * Factory: prefers native Direct3D 12 / Vulkan / Metal WebGPU when available,
 * seamlessly falling back to the optimized WebGL StudioRenderer.
 */
export async function createBestRenderer(canvas: HTMLCanvasElement, opts: RendererInitOptions): Promise<AnyStudioRenderer> {
  const core = await getSharedWebGpuCore();
  if (core) {
    const gpuCtx = canvas.getContext('webgpu' as GpuAny) as GpuAny;
    if (gpuCtx) {
      return new WebGpuStudioRenderer(canvas, gpuCtx, core, opts);
    }
  }
  return new StudioRenderer(canvas, opts);
}

// ============================================================================
// WebGpuStudioRenderer Instance
// ============================================================================

interface WgPrimitive {
  vbo: GpuAny;
  skinVbo: GpuAny;
  hasSkinData: boolean;
  ibo: GpuAny;
  indexCount: number;
  indexFormat: 'uint16' | 'uint32';
  materialIndex: number;
  hasUV: boolean;
}

interface WgQueuedDraw {
  pr: WgPrimitive;
  mat: GlbMaterial;
  matBg: GpuAny;
  slot: number;
  blend: boolean;
}

interface WgScene {
  parsed: ParsedGlb;
  rig: RigInfo;
  meshes: WgPrimitive[][];
  sceneDummySkinVbo: GpuAny;
  textures: Array<{ tex: GpuAny; view: GpuAny; repeat: boolean } | null>;
  matBindGroups: GpuAny[];
  defaultMatBindGroup: GpuAny;
  normScale: number;
  rootOffset: Vec3;
  targetY: number;
  cachedDrawSig: string;
  cachedModelMats: Float32Array[];
  cachedWorldMats: Float32Array[];
  cachedOpaqueDraws: WgQueuedDraw[];
  cachedBlendDraws: WgQueuedDraw[];
  cachedFloorSlot: number;
  cachedSlotCount: number;
}

interface WgExternalTexSet {
  albedo?: { tex: GpuAny; view: GpuAny };
  normal?: { tex: GpuAny; view: GpuAny };
  orm?: { tex: GpuAny; view: GpuAny };
  emissive?: { tex: GpuAny; view: GpuAny };
  teamEmissive?: { tex: GpuAny; view: GpuAny };
}

const EXTERNAL_KINDS: Record<keyof WgExternalTexSet, MapKind> = {
  albedo: 'color',
  normal: 'normal',
  orm: 'data',
  emissive: 'color',
  teamEmissive: 'data', // red is a blend factor and green an intensity, neither gamma-encoded
};

export class WebGpuStudioRenderer {
  public readonly backendName: 'WebGL' | 'WebGPU' = 'WebGPU';
  private readonly canvas: HTMLCanvasElement;
  private readonly ctx: GpuAny;
  private readonly core: SharedWebGpuCore;

  private msaaTex: GpuAny = null;
  private msaaView: GpuAny = null;
  private depthTex: GpuAny = null;
  private depthView: GpuAny = null;
  private curW = 0;
  private curH = 0;

  private readonly shadowTex: GpuAny;
  private readonly shadowView: GpuAny;
  private lastShadowSig = '';

  private readonly frameUbo: GpuAny;
  private readonly frameData = new Float32Array(44); // 176 bytes -> 192 aligned
  private readonly lightsUbo: GpuAny;
  private readonly lightsData = new Float32Array(4 + MAX_PUNCTUAL_LIGHTS * 16);
  private readonly lightsScratch = new Float32Array(MAX_PUNCTUAL_LIGHTS * 16);
  private readonly jointUbo: GpuAny;
  private readonly jointData = new Float32Array(MAX_JOINTS * 12);
  private readonly skyUbo: GpuAny;
  private readonly skyData = new Float32Array(16);
  private readonly lineUbo: GpuAny;
  private lineVbo: GpuAny;
  private lineVboCap = 4096;

  private drawCap = 64;
  private drawUbo: GpuAny;
  private drawData: Float32Array;
  private drawBg: GpuAny;

  private shadowDrawCap = 64;
  private shadowDrawUbo: GpuAny;
  private shadowDrawData: Float32Array;
  private shadowBg: GpuAny;

  private frameBg: GpuAny;
  private readonly skyBg: GpuAny;
  private readonly lineBg: GpuAny;

  private readonly dummySkinVbo: GpuAny;
  private readonly floorVbo: GpuAny;
  private readonly floorIbo: GpuAny;
  private readonly floorMatBg: GpuAny;
  private readonly terrainCache = new Map<'ground' | 'seabed' | 'ocean', { vbo: GpuAny; ibo: GpuAny; count: number }>();

  private scene: WgScene | null = null;
  private externalTex: WgExternalTexSet = {};
  private destroyed = false;

  // Public camera, animation & Rig Tester state (100% parity with StudioRenderer)
  public yaw: number;
  public pitch: number;
  public distance: number;
  private autoDistance = 5.8;
  private readonly initYaw: number;
  private readonly initPitch: number;
  private readonly initDistanceOverride?: number;
  private panOffset: Vec3 = [0, 0, 0];

  public animate: boolean;
  public autoRotate: boolean;
  public showFloor: boolean;
  public showGrid: boolean;
  public hover: number;
  public sceneType: ViewerScene;
  public teamCol: Vec3 = [-1, 0, 0];

  public activeClipIndex = 0;
  public animSpeed = 1.0;
  public turretYawDeg = 0;
  public gunPitchDeg = 0;
  public steerDeg = 0;
  public aimSweep = false;
  public barrelSpin = false;
  public showMuzzles = false;
  public showBones = false;
  public onFrameTick?: (timeSec: number, durationSec: number) => void;
  private readonly boneOverrides = new Map<string, [number, number, number]>();
  private readonly turretOverrides = new Map<string, { yawDeg: number; pitchDeg: number }>();

  private animTime = 0;
  private sceneTime = 0;
  private sweepTime = 0;
  private spinAngleRad = 0;
  private lastFrameMs = 0;
  private rafId = 0;
  private wheelIdleTimer = 0;
  private wheelZooming = false;
  private isVisible = true;
  private pendingVisibleRender = false;
  private isRunning = false;

  private dragMode: 'none' | 'orbit' | 'pan' = 'none';
  private lastX = 0;
  private lastY = 0;

  private io: IntersectionObserver | null = null;
  private ro: ResizeObserver | null = null;
  private readonly onVisChange: () => void;
  private readonly onPointerDown: (e: PointerEvent) => void;
  private readonly onPointerMove: (e: PointerEvent) => void;
  private readonly onPointerUp: () => void;
  private readonly onWheel: (e: WheelEvent) => void;
  private readonly onDblClick: () => void;
  private readonly onContextMenu: (e: MouseEvent) => void;

  constructor(canvas: HTMLCanvasElement, gpuCtx: GpuAny, core: SharedWebGpuCore, opts: RendererInitOptions) {
    this.canvas = canvas;
    this.ctx = gpuCtx;
    this.core = core;
    const { device, format } = core;

    gpuCtx.configure({ device, format, alphaMode: 'opaque' });

    this.shadowTex = device.createTexture({
      size: [SHADOW_SIZE, SHADOW_SIZE, 1],
      format: 'depth32float',
      usage: GPUTextureUsageFlags.RENDER_ATTACHMENT | GPUTextureUsageFlags.TEXTURE_BINDING,
    });
    this.shadowView = this.shadowTex.createView();

    this.frameUbo = device.createBuffer({ size: 256, usage: GPUBufferUsageFlags.UNIFORM | GPUBufferUsageFlags.COPY_DST });
    this.lightsUbo = device.createBuffer({ size: 16 + MAX_PUNCTUAL_LIGHTS * 64, usage: GPUBufferUsageFlags.UNIFORM | GPUBufferUsageFlags.COPY_DST });
    this.jointUbo = device.createBuffer({ size: MAX_JOINTS * 48, usage: GPUBufferUsageFlags.UNIFORM | GPUBufferUsageFlags.COPY_DST });
    this.skyUbo = device.createBuffer({ size: 64, usage: GPUBufferUsageFlags.UNIFORM | GPUBufferUsageFlags.COPY_DST });
    this.lineUbo = device.createBuffer({ size: 64, usage: GPUBufferUsageFlags.UNIFORM | GPUBufferUsageFlags.COPY_DST });
    this.lineVbo = device.createBuffer({ size: this.lineVboCap, usage: GPUBufferUsageFlags.VERTEX | GPUBufferUsageFlags.COPY_DST });

    this.drawData = new Float32Array((this.drawCap * MAT_STRIDE) / 4);
    this.drawUbo = device.createBuffer({ size: this.drawCap * MAT_STRIDE, usage: GPUBufferUsageFlags.UNIFORM | GPUBufferUsageFlags.COPY_DST });
    this.drawBg = device.createBindGroup({
      layout: core.drawBgl,
      entries: [{ binding: 0, resource: { buffer: this.drawUbo, size: MAT_STRIDE } }],
    });

    this.shadowDrawData = new Float32Array((this.shadowDrawCap * MAT_STRIDE) / 4);
    this.shadowDrawUbo = device.createBuffer({ size: this.shadowDrawCap * MAT_STRIDE, usage: GPUBufferUsageFlags.UNIFORM | GPUBufferUsageFlags.COPY_DST });
    this.shadowBg = device.createBindGroup({
      layout: core.shadowBgl,
      entries: [
        { binding: 0, resource: { buffer: this.shadowDrawUbo, size: MAT_STRIDE } },
        { binding: 1, resource: { buffer: this.jointUbo } },
      ],
    });

    this.frameBg = this.buildFrameBindGroup();
    this.skyBg = device.createBindGroup({
      layout: core.skyBgl,
      entries: [
        { binding: 0, resource: { buffer: this.skyUbo } },
        { binding: 1, resource: core.noiseView },
        { binding: 2, resource: core.linearRepeatSamp },
      ],
    });
    this.lineBg = device.createBindGroup({
      layout: core.lineBgl,
      entries: [{ binding: 0, resource: { buffer: this.lineUbo } }],
    });

    this.dummySkinVbo = device.createBuffer({ size: 32, usage: GPUBufferUsageFlags.VERTEX | GPUBufferUsageFlags.COPY_DST });
    device.queue.writeBuffer(this.dummySkinVbo, 0, new Float32Array([0, 0, 0, 0, 1, 0, 0, 0]));

    const floorVerts = new Float32Array([
      -95, 0, -95,  0, 1, 0,  1, 0, 0, 1,  0, 0,
       95, 0, -95,  0, 1, 0,  1, 0, 0, 1,  1, 0,
       95, 0,  95,  0, 1, 0,  1, 0, 0, 1,  1, 1,
      -95, 0,  95,  0, 1, 0,  1, 0, 0, 1,  0, 1,
    ]);
    const floorIdx = new Uint16Array([0, 2, 1, 0, 3, 2, 0, 0]); // pad to 4-byte multiple
    this.floorVbo = device.createBuffer({ size: floorVerts.byteLength, usage: GPUBufferUsageFlags.VERTEX | GPUBufferUsageFlags.COPY_DST });
    device.queue.writeBuffer(this.floorVbo, 0, floorVerts);
    this.floorIbo = device.createBuffer({ size: floorIdx.byteLength, usage: GPUBufferUsageFlags.INDEX | GPUBufferUsageFlags.COPY_DST });
    device.queue.writeBuffer(this.floorIbo, 0, floorIdx);

    this.floorMatBg = device.createBindGroup({
      layout: core.matBgl,
      entries: [
        { binding: 0, resource: core.whiteView },
        { binding: 1, resource: core.whiteView },
        { binding: 2, resource: core.normalView },
        { binding: 3, resource: core.whiteView },
        { binding: 4, resource: core.repeatAnisoSamp },
      ],
    });

    this.initYaw = opts.yaw;
    this.initPitch = opts.pitch;
    this.initDistanceOverride = opts.distance;
    this.yaw = opts.yaw;
    this.pitch = opts.pitch;
    this.distance = opts.distance ?? 5.8;
    this.animate = opts.animate;
    this.autoRotate = opts.autoRotate;
    this.showFloor = opts.showFloor;
    this.showGrid = opts.showGrid;
    this.hover = opts.hover ?? 0;
    this.sceneType = opts.scene ?? 'studio';

    this.onPointerDown = (e: PointerEvent) => {
      this.dragMode = (e.button === 2 || e.shiftKey) ? 'pan' : 'orbit';
      this.lastX = e.clientX;
      this.lastY = e.clientY;
      try { canvas.setPointerCapture(e.pointerId); } catch { /* ignore */ }
      canvas.style.cursor = 'grabbing';
    };
    this.onPointerMove = (e: PointerEvent) => {
      if (this.dragMode === 'none') return;
      const dx = e.clientX - this.lastX;
      const dy = e.clientY - this.lastY;
      this.lastX = e.clientX;
      this.lastY = e.clientY;
      if (this.dragMode === 'orbit') {
        this.yaw -= dx * 0.0075;
        const minPitch = (this.sceneType === 'ground' || this.sceneType === 'ocean' || this.sceneType === 'seabed') ? 0.04 : -0.55;
        this.pitch = Math.max(minPitch, Math.min(1.48, this.pitch + dy * 0.0075));
      } else {
        const panScale = Math.max(0.4, this.distance) * 0.0014;
        const cosY = Math.cos(this.yaw), sinY = Math.sin(this.yaw);
        this.panOffset[0] -= dx * cosY * panScale;
        this.panOffset[2] += dx * sinY * panScale;
        this.panOffset[1] += dy * panScale;
      }
      this.requestSingleRender();
    };
    this.onPointerUp = () => {
      const wasDragging = this.dragMode !== 'none';
      this.dragMode = 'none';
      canvas.style.cursor = 'grab';
      if (wasDragging) this.requestSingleRender();
    };
    this.onWheel = (e: WheelEvent) => {
      e.preventDefault();
      this.distance = Math.max(0.15, Math.min(28.0, this.distance * Math.exp(e.deltaY * 0.0012)));
      this.wheelZooming = true;
      if (this.wheelIdleTimer) clearTimeout(this.wheelIdleTimer);
      this.wheelIdleTimer = window.setTimeout(() => {
        this.wheelIdleTimer = 0;
        this.wheelZooming = false;
        this.requestSingleRender();
      }, 140);
      this.requestSingleRender();
    };
    this.onDblClick = () => this.resetCamera();
    this.onContextMenu = (e: MouseEvent) => e.preventDefault();

    canvas.addEventListener('pointerdown', this.onPointerDown);
    canvas.addEventListener('pointermove', this.onPointerMove);
    canvas.addEventListener('pointerup', this.onPointerUp);
    canvas.addEventListener('pointercancel', this.onPointerUp);
    canvas.addEventListener('wheel', this.onWheel, { passive: false });
    canvas.addEventListener('dblclick', this.onDblClick);
    canvas.addEventListener('contextmenu', this.onContextMenu);

    this.onVisChange = () => {
      this.syncLoop();
      if (typeof document !== 'undefined' && !document.hidden && this.pendingVisibleRender) {
        this.requestSingleRender();
      }
    };
    document.addEventListener('visibilitychange', this.onVisChange);

    if (typeof IntersectionObserver !== 'undefined') {
      if (typeof window !== 'undefined') {
        const rect = canvas.getBoundingClientRect();
        if (rect.height > 0) {
          const vh = window.innerHeight || 900;
          this.isVisible = rect.bottom >= -200 && rect.top <= vh + 200;
        }
      }
      this.io = new IntersectionObserver(entries => {
        const vis = entries[0]?.isIntersecting ?? true;
        const becameVisible = vis && !this.isVisible;
        this.isVisible = vis;
        this.syncLoop();
        if (becameVisible && (this.pendingVisibleRender || this.scene)) {
          this.pendingVisibleRender = false;
          this.requestSingleRender();
        }
      }, { rootMargin: '200px 0px', threshold: 0.01 });
      this.io.observe(canvas);
    }
    if (typeof ResizeObserver !== 'undefined') {
      this.ro = new ResizeObserver(() => this.requestSingleRender());
      this.ro.observe(canvas);
    }
  }

  private buildFrameBindGroup(): GpuAny {
    const { device, frameBgl, noiseView, linearRepeatSamp, clampAnisoSamp, shadowCompSamp, blackView } = this.core;
    return device.createBindGroup({
      layout: frameBgl,
      entries: [
        { binding: 0, resource: { buffer: this.frameUbo } },
        { binding: 1, resource: { buffer: this.jointUbo } },
        { binding: 2, resource: this.shadowView },
        { binding: 3, resource: shadowCompSamp },
        { binding: 4, resource: noiseView },
        { binding: 5, resource: linearRepeatSamp },
        { binding: 6, resource: this.externalTex.teamEmissive?.view || blackView },
        { binding: 7, resource: clampAnisoSamp },
        { binding: 8, resource: { buffer: this.lightsUbo } },
      ],
    });
  }

  private uploadBitmapTex(bmp: ImageBitmap, kind: MapKind): { tex: GpuAny; view: GpuAny } {
    const { device, mips } = this.core;
    const tex = device.createTexture({
      size: [bmp.width, bmp.height, 1],
      mipLevelCount: mipLevelCount(bmp.width, bmp.height),
      format: 'rgba8unorm',
      usage: GPUTextureUsageFlags.TEXTURE_BINDING | GPUTextureUsageFlags.COPY_DST | GPUTextureUsageFlags.RENDER_ATTACHMENT,
    });
    device.queue.copyExternalImageToTexture(
      { source: bmp, flipY: false },
      { texture: tex },
      [bmp.width, bmp.height],
    );
    mips.generate(tex, kind);
    return { tex, view: tex.createView() };
  }

  private rebuildMaterialBindGroups(): void {
    if (!this.scene) return;
    const { device, matBgl, whiteView, normalView, repeatAnisoSamp, clampAnisoSamp } = this.core;
    const { parsed, textures } = this.scene;

    const makeBg = (mat: GlbMaterial) => {
      const alb = this.externalTex.albedo?.view
        || (mat.baseColorTexture >= 0 ? textures[mat.baseColorTexture]?.view : null)
        || whiteView;
      const orm = this.externalTex.orm?.view
        || (mat.metallicRoughnessTexture >= 0 ? textures[mat.metallicRoughnessTexture]?.view : null)
        || (mat.occlusionTexture >= 0 ? textures[mat.occlusionTexture]?.view : null)
        || whiteView;
      const nrm = this.externalTex.normal?.view
        || (mat.normalTexture >= 0 ? textures[mat.normalTexture]?.view : null)
        || normalView;
      const emi = this.externalTex.emissive?.view
        || (mat.emissiveTexture >= 0 ? textures[mat.emissiveTexture]?.view : null)
        || whiteView;
      const repeat = mat.baseColorTexture >= 0 ? (textures[mat.baseColorTexture]?.repeat ?? true) : true;
      return device.createBindGroup({
        layout: matBgl,
        entries: [
          { binding: 0, resource: alb },
          { binding: 1, resource: orm },
          { binding: 2, resource: nrm },
          { binding: 3, resource: emi },
          { binding: 4, resource: repeat ? repeatAnisoSamp : clampAnisoSamp },
        ],
      });
    };

    this.scene.defaultMatBindGroup = makeBg(defaultMaterial());
    this.scene.matBindGroups = parsed.materials.map(makeBg);
    this.scene.cachedDrawSig = '';
  }

  public async loadExternalTextures(textures: ExternalTextures, signal: AbortSignal): Promise<void> {
    const entries: Array<[keyof WgExternalTexSet, string]> = [];
    if (textures.albedo) entries.push(['albedo', textures.albedo]);
    if (textures.normal) entries.push(['normal', textures.normal]);
    if (textures.orm) entries.push(['orm', textures.orm]);
    if (textures.emissive) entries.push(['emissive', textures.emissive]);
    if (textures.teamEmissive) entries.push(['teamEmissive', textures.teamEmissive]);

    await Promise.all(entries.map(async ([key, url]) => {
      const res = await fetch(url, { credentials: 'same-origin', signal });
      if (!res.ok) throw new Error(`Failed to load texture ${key} (${res.status})`);
      const buf = await res.arrayBuffer();
      if (signal.aborted || this.destroyed) return;
      const bmp = await decodeBitmap(new Uint8Array(buf), res.headers.get('content-type') || 'image/png');
      if (signal.aborted || this.destroyed) { bmp.close(); return; }
      this.externalTex[key]?.tex.destroy();
      this.externalTex[key] = this.uploadBitmapTex(bmp, EXTERNAL_KINDS[key]);
      bmp.close();
    }));

    this.frameBg = this.buildFrameBindGroup();
    this.rebuildMaterialBindGroups();
    this.requestSingleRender();
  }

  private disposeScene(): void {
    if (!this.scene) return;
    for (const m of this.scene.meshes) {
      for (const pr of m) {
        pr.vbo.destroy();
        if (pr.hasSkinData) pr.skinVbo.destroy();
        pr.ibo.destroy();
      }
    }
    this.scene.sceneDummySkinVbo?.destroy();
    for (const tx of this.scene.textures) tx?.tex.destroy();
    this.scene = null;
  }

  public async setScene(parsed: ParsedGlb, signal: AbortSignal, preserveCamera = false): Promise<void> {
    if (this.destroyed || signal.aborted) return;
    const { device } = this.core;

    const decoded: Array<ImageBitmap | null> = await Promise.all(
      parsed.images.map(async img => (img.bytes.byteLength ? await decodeBitmap(img.bytes, img.mimeType) : null)),
    );
    if (this.destroyed || signal.aborted) {
      for (const b of decoded) b?.close();
      return;
    }

    this.disposeScene();

    const kinds = textureKinds(parsed.materials, parsed.textures.length);
    const textures = parsed.textures.map((tx, i) => {
      const bmp = tx.source >= 0 ? decoded[tx.source] : null;
      if (!bmp) return null;
      const uploaded = this.uploadBitmapTex(bmp, kinds[i]);
      const repeat = tx.wrapS === 10497 && tx.wrapT === 10497;
      return { ...uploaded, repeat };
    });
    for (const b of decoded) b?.close();

    // Allocate a single shared dummy skin buffer per scene sized to the largest non-skinned primitive
    // (never destroyed mid-loop or across sibling viewers on multi-viewer pages!)
    let maxStaticVerts = 1;
    for (const m of parsed.meshes) {
      for (const pr of m.primitives) {
        if (!pr.skinData) {
          maxStaticVerts = Math.max(maxStaticVerts, Math.ceil(pr.vertices.length / 12));
        }
      }
    }
    const dummyFill = new Float32Array(maxStaticVerts * 8);
    for (let i = 4; i < dummyFill.length; i += 8) dummyFill[i] = 1;
    const sceneDummySkinVbo = device.createBuffer({
      size: Math.max(32, dummyFill.byteLength),
      usage: GPUBufferUsageFlags.VERTEX | GPUBufferUsageFlags.COPY_DST,
    });
    device.queue.writeBuffer(sceneDummySkinVbo, 0, dummyFill);

    const maxJ = MAX_JOINTS - 1;
    const meshes: WgPrimitive[][] = parsed.meshes.map(m =>
      m.primitives.map(pr => {
        const vLen = Math.ceil(pr.vertices.byteLength / 4) * 4;
        const vbo = device.createBuffer({ size: Math.max(48, vLen), usage: GPUBufferUsageFlags.VERTEX | GPUBufferUsageFlags.COPY_DST });
        device.queue.writeBuffer(vbo, 0, pr.vertices);

        let skinVbo = sceneDummySkinVbo;
        let hasSkinData = false;
        if (pr.skinData) {
          const clamped = new Float32Array(pr.skinData.length);
          clamped.set(pr.skinData);
          for (let i = 0; i < clamped.length; i += 8) {
            clamped[i] = Math.max(0, Math.min(maxJ, clamped[i]));
            clamped[i + 1] = Math.max(0, Math.min(maxJ, clamped[i + 1]));
            clamped[i + 2] = Math.max(0, Math.min(maxJ, clamped[i + 2]));
            clamped[i + 3] = Math.max(0, Math.min(maxJ, clamped[i + 3]));
          }
          skinVbo = device.createBuffer({ size: Math.max(32, clamped.byteLength), usage: GPUBufferUsageFlags.VERTEX | GPUBufferUsageFlags.COPY_DST });
          device.queue.writeBuffer(skinVbo, 0, clamped);
          hasSkinData = true;
        }

        const isU32 = pr.indices instanceof Uint32Array;
        let idxUpload: Uint16Array | Uint32Array = pr.indices;
        if (!isU32 && (idxUpload.byteLength % 4 !== 0)) {
          const padded = new Uint16Array(idxUpload.length + 1);
          padded.set(idxUpload);
          idxUpload = padded;
        }
        const ibo = device.createBuffer({ size: Math.max(4, idxUpload.byteLength), usage: GPUBufferUsageFlags.INDEX | GPUBufferUsageFlags.COPY_DST });
        device.queue.writeBuffer(ibo, 0, idxUpload);

        return {
          vbo,
          skinVbo,
          hasSkinData,
          ibo,
          indexCount: pr.indexCount,
          indexFormat: isU32 ? 'uint32' : 'uint16',
          materialIndex: pr.materialIndex,
          hasUV: pr.hasUV,
        };
      }),
    );

    const rig = inspectRig(parsed);
    const normScale = 2.5 / Math.max(0.05, parsed.radius);
    const minX = Number.isFinite(parsed.bounds.min[0]) ? parsed.bounds.min[0] : -1;
    const maxX = Number.isFinite(parsed.bounds.max[0]) ? parsed.bounds.max[0] : 1;
    const minY = Number.isFinite(parsed.bounds.min[1]) ? parsed.bounds.min[1] : 0;
    const maxY = Number.isFinite(parsed.bounds.max[1]) ? parsed.bounds.max[1] : 2;
    const minZ = Number.isFinite(parsed.bounds.min[2]) ? parsed.bounds.min[2] : -1;
    const maxZ = Number.isFinite(parsed.bounds.max[2]) ? parsed.bounds.max[2] : 1;
    const floorClearance = 0.04 + this.hover;
    const normW = Math.max(maxX - minX, maxZ - minZ) * normScale;
    const normH = (maxY - minY) * normScale;
    const rootOffset: Vec3 = [-parsed.center[0], -minY + floorClearance / normScale, -parsed.center[2]];
    const targetY = Math.max(0.25, normH * 0.48 + floorClearance);

    const tanHalfFov = Math.tan(0.28);
    const fitH = (normH * 0.64) / tanHalfFov + normW * 0.42;
    const fitW = (normW * 0.56) / tanHalfFov + normH * 0.25;
    this.autoDistance = Math.max(4.8, Math.min(12.5, Math.max(fitH, fitW, 5.6)));

    if (parsed.animations.length === 0) {
      this.activeClipIndex = -1;
    } else if (this.activeClipIndex >= parsed.animations.length) {
      this.activeClipIndex = 0;
    }

    this.scene = {
      parsed,
      rig,
      meshes,
      sceneDummySkinVbo,
      textures,
      matBindGroups: [],
      defaultMatBindGroup: this.floorMatBg,
      normScale,
      rootOffset,
      targetY,
      cachedDrawSig: '',
      cachedModelMats: [],
      cachedWorldMats: [],
      cachedOpaqueDraws: [],
      cachedBlendDraws: [],
      cachedFloorSlot: -1,
      cachedSlotCount: 0,
    };
    this.rebuildMaterialBindGroups();
    this.lastShadowSig = '';

    if (!preserveCamera) {
      this.distance = this.initDistanceOverride ?? this.autoDistance;
      this.panOffset = [0, 0, 0];
    }
    this.syncLoop();
    this.requestSingleRender();
  }

  public resetCamera(): void {
    this.yaw = this.initYaw;
    this.pitch = this.initPitch;
    this.distance = this.initDistanceOverride ?? this.autoDistance;
    this.panOffset = [0, 0, 0];
    this.requestSingleRender();
  }

  public hasAnimations(): boolean { return Boolean(this.scene?.parsed.animations.length); }
  public getAnimationNames(): string[] { return this.scene ? this.scene.parsed.animations.map(a => a.name) : []; }
  public getActiveClipDuration(): number {
    if (!this.scene || this.activeClipIndex < 0) return 0;
    return this.scene.parsed.animations[this.activeClipIndex]?.duration ?? 0;
  }
  public getAnimTime(): number {
    const dur = this.getActiveClipDuration();
    return dur > 0 ? ((this.animTime % dur) + dur) % dur : 0;
  }
  public setAnimTime(sec: number): void { this.animTime = Math.max(0, sec); this.requestSingleRender(); }
  public setActiveClip(index: number): void {
    if (!this.scene) return;
    const n = this.scene.parsed.animations.length;
    this.activeClipIndex = index >= 0 && index < n ? index : -1;
    this.animTime = 0;
    this.syncLoop();
    this.requestSingleRender();
  }
  public getRigInfo(): RigInfo | null { return this.scene ? this.scene.rig : null; }
  public setBoneOverride(boneName: string, rxDeg: number, ryDeg: number, rzDeg: number): void {
    if (rxDeg === 0 && ryDeg === 0 && rzDeg === 0) this.boneOverrides.delete(boneName);
    else this.boneOverrides.set(boneName, [rxDeg, ryDeg, rzDeg]);
    this.requestSingleRender();
  }
  public getBoneOverride(boneName: string): [number, number, number] {
    return this.boneOverrides.get(boneName) || [0, 0, 0];
  }
  public getTurretOverride(turretId: string): { yawDeg: number; pitchDeg: number } {
    return this.turretOverrides.get(turretId) || { yawDeg: 0, pitchDeg: 0 };
  }
  public setTurretYaw(turretId: string, yawDeg: number): void {
    const cur = this.turretOverrides.get(turretId) || { yawDeg: 0, pitchDeg: 0 };
    cur.yawDeg = yawDeg;
    this.turretOverrides.set(turretId, cur);
    this.requestSingleRender();
  }
  public setTurretPitch(turretId: string, pitchDeg: number): void {
    const cur = this.turretOverrides.get(turretId) || { yawDeg: 0, pitchDeg: 0 };
    cur.pitchDeg = pitchDeg;
    this.turretOverrides.set(turretId, cur);
    this.requestSingleRender();
  }
  public resetRigPose(): void {
    this.turretYawDeg = 0;
    this.gunPitchDeg = 0;
    this.steerDeg = 0;
    this.aimSweep = false;
    this.barrelSpin = false;
    this.sweepTime = 0;
    this.spinAngleRad = 0;
    this.boneOverrides.clear();
    this.turretOverrides.clear();
    this.syncLoop();
    this.requestSingleRender();
  }
  public setSceneType(scene: ViewerScene): void {
    this.sceneType = scene;
    if (scene === 'ground' || scene === 'ocean' || scene === 'seabed') {
      this.pitch = Math.max(0.04, this.pitch);
    }
    this.syncLoop();
    this.requestSingleRender();
  }

  private getTerrainGpu(kind: 'ground' | 'seabed' | 'ocean'): { vbo: GpuAny; ibo: GpuAny; count: number } {
    const cached = this.terrainCache.get(kind);
    if (cached) return cached;
    const geom = buildTerrainMesh(kind);
    const { device } = this.core;
    const vbo = device.createBuffer({ size: geom.vertices.byteLength, usage: GPUBufferUsageFlags.VERTEX | GPUBufferUsageFlags.COPY_DST });
    device.queue.writeBuffer(vbo, 0, geom.vertices);
    const ibo = device.createBuffer({ size: geom.indices.byteLength, usage: GPUBufferUsageFlags.INDEX | GPUBufferUsageFlags.COPY_DST });
    device.queue.writeBuffer(ibo, 0, geom.indices);
    const entry = { vbo, ibo, count: geom.indexCount };
    this.terrainCache.set(kind, entry);
    return entry;
  }

  private ensureAttachments(w: number, h: number): void {
    if (this.curW === w && this.curH === h && this.msaaView && this.depthView) return;
    this.msaaTex?.destroy();
    this.depthTex?.destroy();
    const { device, format } = this.core;
    this.msaaTex = device.createTexture({
      size: [w, h, 1],
      sampleCount: MSAA_SAMPLES,
      format,
      usage: GPUTextureUsageFlags.RENDER_ATTACHMENT,
    });
    this.msaaView = this.msaaTex.createView();
    this.depthTex = device.createTexture({
      size: [w, h, 1],
      sampleCount: MSAA_SAMPLES,
      format: 'depth24plus',
      usage: GPUTextureUsageFlags.RENDER_ATTACHMENT,
    });
    this.depthView = this.depthTex.createView();
    this.curW = w;
    this.curH = h;
  }

  private ensureDrawCapacity(needed: number): void {
    if (needed <= this.drawCap) return;
    while (this.drawCap < needed) this.drawCap *= 2;
    this.drawUbo.destroy();
    this.drawData = new Float32Array((this.drawCap * MAT_STRIDE) / 4);
    this.drawUbo = this.core.device.createBuffer({
      size: this.drawCap * MAT_STRIDE,
      usage: GPUBufferUsageFlags.UNIFORM | GPUBufferUsageFlags.COPY_DST,
    });
    this.drawBg = this.core.device.createBindGroup({
      layout: this.core.drawBgl,
      entries: [{ binding: 0, resource: { buffer: this.drawUbo, size: MAT_STRIDE } }],
    });
  }

  private ensureShadowDrawCapacity(needed: number): void {
    if (needed <= this.shadowDrawCap) return;
    while (this.shadowDrawCap < needed) this.shadowDrawCap *= 2;
    this.shadowDrawUbo.destroy();
    this.shadowDrawData = new Float32Array((this.shadowDrawCap * MAT_STRIDE) / 4);
    this.shadowDrawUbo = this.core.device.createBuffer({
      size: this.shadowDrawCap * MAT_STRIDE,
      usage: GPUBufferUsageFlags.UNIFORM | GPUBufferUsageFlags.COPY_DST,
    });
    this.shadowBg = this.core.device.createBindGroup({
      layout: this.core.shadowBgl,
      entries: [
        { binding: 0, resource: { buffer: this.shadowDrawUbo, size: MAT_STRIDE } },
        { binding: 1, resource: { buffer: this.jointUbo } },
      ],
    });
  }

  public syncLoop(): void {
    if (this.destroyed) return;
    const hidden = typeof document !== 'undefined' && document.hidden;
    const clipPlaying = this.animate && this.activeClipIndex >= 0 && this.hasAnimations();
    const animatedBackdrop = this.sceneType === 'seabed' || this.sceneType === 'sky' || this.sceneType === 'ocean';
    const needsAnim = Boolean(this.scene) && (
      this.autoRotate || clipPlaying || this.aimSweep || this.barrelSpin || animatedBackdrop
    );
    const shouldRun = this.isVisible && !hidden && needsAnim;
    if (shouldRun && !this.isRunning) {
      this.isRunning = true;
      this.lastFrameMs = performance.now();
      this.rafId = requestAnimationFrame(this.tick);
    } else if (!shouldRun && this.isRunning) {
      this.isRunning = false;
      if (this.rafId) { cancelAnimationFrame(this.rafId); this.rafId = 0; }
    }
  }

  public requestSingleRender(): void {
    if (this.destroyed || this.isRunning) return;
    const hidden = typeof document !== 'undefined' && document.hidden;
    if (!this.isVisible || hidden) {
      this.pendingVisibleRender = true;
      return;
    }
    if (this.rafId) return;
    this.rafId = requestAnimationFrame(now => {
      this.rafId = 0;
      this.renderFrame(now, 0);
    });
  }

  private readonly tick = (now: number): void => {
    if (this.destroyed || !this.isRunning) return;
    const dt = Math.min(0.1, Math.max(0, (now - this.lastFrameMs) * 0.001));
    this.lastFrameMs = now;
    this.renderFrame(now, dt);
    if (this.isRunning) this.rafId = requestAnimationFrame(this.tick);
  };

  private writeDrawSlot(slot: number, model: Float32Array, mat: GlbMaterial, hasUV: boolean, hasNrmTex: boolean, useSkin: boolean, mode: number): void {
    const base = (slot * MAT_STRIDE) / 4; // 64 floats per slot
    const d = this.drawData;
    d.set(model, base);
    const nm = M4.normalMat3(model);
    d[base + 16] = nm[0]; d[base + 17] = nm[1]; d[base + 18] = nm[2]; d[base + 19] = 0;
    d[base + 20] = nm[3]; d[base + 21] = nm[4]; d[base + 22] = nm[5]; d[base + 23] = 0;
    d[base + 24] = nm[6]; d[base + 25] = nm[7]; d[base + 26] = nm[8]; d[base + 27] = 0;
    d[base + 28] = mat.baseColorFactor[0];
    d[base + 29] = mat.baseColorFactor[1];
    d[base + 30] = mat.baseColorFactor[2];
    d[base + 31] = mat.baseColorFactor[3];

    const hasEmiTex = Boolean(this.externalTex.emissive || mat.emissiveTexture >= 0);
    const ef = mat.emissiveFactor;
    const efZero = ef[0] === 0 && ef[1] === 0 && ef[2] === 0;
    if (hasEmiTex && efZero && this.externalTex.emissive) {
      d[base + 32] = 1; d[base + 33] = 1; d[base + 34] = 1;
    } else {
      d[base + 32] = ef[0]; d[base + 33] = ef[1]; d[base + 34] = ef[2];
    }
    d[base + 35] = mat.emissiveStrength;
    d[base + 36] = this.externalTex.orm ? 1.0 : mat.metallicFactor;
    d[base + 37] = this.externalTex.orm ? 1.0 : mat.roughnessFactor;
    d[base + 38] = mat.normalScale;
    d[base + 39] = (this.externalTex.orm || mat.occlusionTexture >= 0) ? mat.occlusionStrength : 0.0;
    d[base + 40] = mat.clearcoatFactor;
    d[base + 41] = mat.clearcoatRoughnessFactor;
    d[base + 42] = mat.dielectricF0;
    d[base + 43] = hasNrmTex && hasUV ? 1.0 : 0.0;
    d[base + 44] = mat.alphaMode === 'MASK' ? mat.alphaCutoff : 0.0;
    d[base + 45] = useSkin ? 1.0 : 0.0;
    d[base + 46] = mode;
    d[base + 47] = 0.0;
  }

  private renderFrame(_now: number, dt: number): void {
    if (this.destroyed) return;
    const { core } = this;
    const { device } = core;

    // Dynamic DPR cap: 1.5 during active camera orbit/pan/wheel drag, full 2.0 on idle settle
    const maxDpr = (this.dragMode !== 'none' || this.wheelZooming) ? 1.5 : 2.0;
    const dpr = Math.min(window.devicePixelRatio || 1, maxDpr);
    const w = Math.max(1, Math.round(this.canvas.clientWidth * dpr));
    const h = Math.max(1, Math.round(this.canvas.clientHeight * dpr));
    if (this.canvas.width !== w || this.canvas.height !== h) {
      this.canvas.width = w;
      this.canvas.height = h;
    }
    this.ensureAttachments(w, h);

    if (this.autoRotate && this.dragMode === 'none') this.yaw += dt * 0.42;
    this.sceneTime += dt;
    const activeClip = (this.scene && this.activeClipIndex >= 0)
      ? this.scene.parsed.animations[this.activeClipIndex]
      : undefined;
    if (this.animate && activeClip) this.animTime += dt * this.animSpeed;
    if (this.aimSweep) this.sweepTime += dt;
    if (this.barrelSpin) this.spinAngleRad = (this.spinAngleRad + dt * Math.PI * 4.0) % (Math.PI * 2.0);

    const baseTargetY = this.scene ? this.scene.targetY : 1.0;
    const target: Vec3 = [this.panOffset[0], baseTargetY + this.panOffset[1], this.panOffset[2]];
    const eye: Vec3 = [
      target[0] + Math.sin(this.yaw) * Math.cos(this.pitch) * this.distance,
      target[1] + Math.sin(this.pitch) * this.distance,
      target[2] + Math.cos(this.yaw) * Math.cos(this.pitch) * this.distance,
    ];
    const vp = M4.mul(perspZeroToOne(0.56, w / h, 0.02, 180.0), M4.lookAt(eye, target, [0, 1, 0]));
    const lightVP = M4.mul(
      orthoZeroToOne(-4.2, 4.2, -4.2, 4.2, 1.5, 24.0),
      M4.lookAt([-5.5, 8.8, 8.2], [0, baseTargetY * 0.65, 0], [0, 1, 0]),
    );

    const isInterior = this.sceneType === 'interior';
    const useShadow = Boolean(!isInterior && this.scene);
    const sceneId = SCENE_IDS[this.sceneType] ?? 0;
    this.frameData.set(vp, 0);
    this.frameData.set(lightVP, 16);
    this.frameData[32] = eye[0]; this.frameData[33] = eye[1]; this.frameData[34] = eye[2]; this.frameData[35] = sceneId;
    this.frameData[36] = this.teamCol[0]; this.frameData[37] = this.teamCol[1]; this.frameData[38] = this.teamCol[2]; this.frameData[39] = this.sceneTime;
    this.frameData[40] = this.externalTex.teamEmissive ? 1.0 : 0.0;
    this.frameData[41] = useShadow ? 1.0 : 0.0;
    this.frameData[42] = 1.9;
    this.frameData[43] = this.showGrid ? 1.0 : 0.0;
    device.queue.writeBuffer(this.frameUbo, 0, this.frameData);

    // Sky camera basis
    let fx = target[0] - eye[0], fy = target[1] - eye[1], fz = target[2] - eye[2];
    const fl = Math.hypot(fx, fy, fz) || 1;
    fx /= fl; fy /= fl; fz /= fl;
    let rx = -fz, ry = 0, rz = fx;
    const rl = Math.hypot(rx, ry, rz) || 1;
    rx /= rl; ry /= rl; rz /= rl;
    const ux = ry * fz - rz * fy, uy = rz * fx - rx * fz, uz = rx * fy - ry * fx;
    this.skyData[0] = rx; this.skyData[1] = ry; this.skyData[2] = rz; this.skyData[3] = Math.tan(0.56 * 0.5);
    this.skyData[4] = ux; this.skyData[5] = uy; this.skyData[6] = uz; this.skyData[7] = w / h;
    this.skyData[8] = fx; this.skyData[9] = fy; this.skyData[10] = fz; this.skyData[11] = sceneId;
    this.skyData[12] = this.sceneTime;
    device.queue.writeBuffer(this.skyUbo, 0, this.skyData);

    let worldMats: Float32Array[] = [];
    let needShadowPass = false;
    let opaqueDraws: WgQueuedDraw[] = [];
    let blendDraws: WgQueuedDraw[] = [];
    let floorSlot = -1;

    if (this.scene) {
      const { parsed, rig, meshes, textures, normScale, rootOffset } = this.scene;
      if (activeClip && this.onFrameTick) {
        const dur = activeClip.duration;
        this.onFrameTick(dur > 0 ? ((this.animTime % dur) + dur) % dur : 0, dur);
      }

      const animPart = activeClip ? this.animTime.toFixed(3) : 'static';
      const oceanPart = this.sceneType === 'ocean' ? this.sceneTime.toFixed(2) : '0';
      const rigPart = `${this.turretYawDeg},${this.gunPitchDeg},${this.steerDeg},${this.aimSweep ? this.sweepTime.toFixed(3) : 0},${this.barrelSpin ? this.spinAngleRad.toFixed(2) : 0},${this.boneOverrides.size},${this.turretOverrides.size}`;
      const poseSig = `${this.activeClipIndex}|${animPart}|${oceanPart}|${rigPart}`;
      const studioFloorKey = this.sceneType === 'studio' && this.showFloor ? '1' : '0';
      const drawSig = `${poseSig}|floor:${studioFloorKey}`;
      const forcePoseUpdate = this.boneOverrides.size > 0 || this.turretOverrides.size > 0;

      // Static matrix, drawUbo & punctual-light freezing: zero per-draw CPU math or UBO uploads during camera orbit!
      if (drawSig === this.scene.cachedDrawSig && !forcePoseUpdate) {
        worldMats = this.scene.cachedWorldMats;
        opaqueDraws = this.scene.cachedOpaqueDraws;
        blendDraws = this.scene.cachedBlendDraws;
        floorSlot = this.scene.cachedFloorSlot;
      } else {
        const poses = activeClip ? evaluateAnimation(activeClip, this.animTime) : null;
        let oceanRoot = M4.ident();
        if (this.sceneType === 'ocean') {
          const t = this.sceneTime;
          oceanRoot = M4.mul(
            M4.trans(0, -0.22 + Math.sin(t * 1.45) * 0.042, 0),
            M4.mul(M4.rotZ(Math.sin(t * 1.15) * 0.030), M4.rotX(Math.cos(t * 1.35) * 0.022)),
          );
        }
        const rootBase = M4.mul(oceanRoot, M4.mul(M4.scale(normScale, normScale, normScale), M4.trans(rootOffset[0], rootOffset[1], rootOffset[2])));

        const DEG = Math.PI / 180;
        const steerRad = this.steerDeg * DEG;
        const nodeYawRad = new Map<number, number>();
        const nodePitchRad = new Map<number, number>();
        if (rig.turretGroups.length > 1) {
          for (let gi = 0; gi < rig.turretGroups.length; gi++) {
            const grp = rig.turretGroups[gi];
            const ov = this.turretOverrides.get(grp.id);
            const sweepYaw = this.aimSweep ? 75.0 * Math.sin(this.sweepTime * (1.1 + gi * 0.33) + gi * 1.65) : 0;
            const sweepPitch = this.aimSweep ? 8.0 + 16.0 * Math.sin(this.sweepTime * (1.75 + gi * 0.37) + gi * 1.1) : 0;
            if (grp.yawNode >= 0) nodeYawRad.set(grp.yawNode, ((ov?.yawDeg ?? 0) + sweepYaw) * DEG);
            const yawPos = grp.yawNode >= 0 ? parsed.nodeIndexToPos.get(grp.yawNode) : undefined;
            const yawHasFlip = yawPos !== undefined && Math.abs(parsed.nodes[yawPos].rotation[1]) >= 0.5;
            for (const pNode of grp.pitchNodes) {
              const pPos = parsed.nodeIndexToPos.get(pNode);
              const pitchHasFlip = pPos !== undefined && Math.abs(parsed.nodes[pPos].rotation[1]) >= 0.5;
              nodePitchRad.set(pNode, ((ov?.pitchDeg ?? 0) + sweepPitch) * DEG * (grp.isAft && !yawHasFlip && !pitchHasFlip ? -1 : 1));
            }
          }
        } else {
          const effYawRad = (this.turretYawDeg + (this.aimSweep ? 75.0 * Math.sin(this.sweepTime * 1.15) : 0)) * DEG;
          const effPitchRad = (this.gunPitchDeg + (this.aimSweep ? 8.0 + 18.0 * Math.sin(this.sweepTime * 1.85) : 0)) * DEG;
          for (const n of rig.turretYawNodes) nodeYawRad.set(n, effYawRad);
          for (const n of rig.gunPitchNodes) nodePitchRad.set(n, effPitchRad);
        }

        const waistSet = rig.waistNodes.length ? new Set(rig.waistNodes) : null;
        const steerFSet = rig.steerFrontNodes.length ? new Set(rig.steerFrontNodes) : null;
        const steerMSet = rig.steerMidNodes.length ? new Set(rig.steerMidNodes) : null;
        const spinSet = rig.spinNodes.length ? new Set(rig.spinNodes) : null;

        const modelMats = new Array<Float32Array>(parsed.nodes.length);
        worldMats = new Array<Float32Array>(parsed.nodes.length);

        for (let i = 0; i < parsed.nodes.length; i++) {
          const nd = parsed.nodes[i];
          const pose = poses?.get(nd.nodeIndex);
          let ox = 0, oy = 0, oz = 0;
          const tYaw = nodeYawRad.get(nd.nodeIndex);
          if (tYaw !== undefined) oy += tYaw;
          const tPitch = nodePitchRad.get(nd.nodeIndex);
          if (tPitch !== undefined) ox -= tPitch;
          if (waistSet?.has(nd.nodeIndex) || steerFSet?.has(nd.nodeIndex)) oy += steerRad;
          if (steerMSet?.has(nd.nodeIndex)) oy += steerRad * 0.45;
          if (this.barrelSpin && spinSet?.has(nd.nodeIndex)) oz += this.spinAngleRad;
          const manual = this.boneOverrides.get(nd.name);
          if (manual) { ox += manual[0] * DEG; oy += manual[1] * DEG; oz += manual[2] * DEG; }

          const hasOverride = ox !== 0 || oy !== 0 || oz !== 0;
          let loc: Float32Array;
          if (!pose && !hasOverride && nd.matrix) {
            loc = nd.matrix;
          } else {
            const baseR: Quat = pose?.rotation || nd.rotation;
            const rot: Quat = hasOverride ? quatNormalize(quatMul(baseR, quatFromEulerXYZ(ox, oy, oz))) : baseR;
            loc = M4.trs(pose?.translation || nd.translation, rot, pose?.scale || nd.scale);
          }
          modelMats[i] = nd.parent < 0 ? loc : M4.mul(modelMats[nd.parent], loc);
          worldMats[i] = M4.mul(rootBase, modelMats[i]);
        }

        // Upload KHR_lights_punctual once per pose change
        const lightCount = packPunctualLights(parsed, worldMats, normScale, this.lightsScratch, MAX_PUNCTUAL_LIGHTS);
        this.lightsData.fill(0);
        this.lightsData[0] = lightCount;
        this.lightsData.set(this.lightsScratch, 4);
        device.queue.writeBuffer(this.lightsUbo, 0, this.lightsData);

        if (parsed.skins.length) {
          const skin = parsed.skins[0];
          const count = Math.min(skin.joints.length, MAX_JOINTS);
          for (let j = 0; j < count; j++) {
            const jPos = parsed.nodeIndexToPos.get(skin.joints[j]);
            const jm = jPos !== undefined ? M4.mul(modelMats[jPos], skin.inverseBindMatrices[j]) : M4.ident();
            const off = j * 12;
            this.jointData[off] = jm[0];     this.jointData[off + 1] = jm[4];  this.jointData[off + 2] = jm[8];   this.jointData[off + 3] = jm[12];
            this.jointData[off + 4] = jm[1]; this.jointData[off + 5] = jm[5];  this.jointData[off + 6] = jm[9];   this.jointData[off + 7] = jm[13];
            this.jointData[off + 8] = jm[2]; this.jointData[off + 9] = jm[6];  this.jointData[off + 10] = jm[10]; this.jointData[off + 11] = jm[14];
          }
          device.queue.writeBuffer(this.jointUbo, 0, this.jointData);
        }

        let totalPrims = 1;
        for (const nd of parsed.nodes) {
          if (nd.mesh >= 0 && meshes[nd.mesh]) totalPrims += meshes[nd.mesh].length;
        }
        this.ensureDrawCapacity(totalPrims);
        this.ensureShadowDrawCapacity(totalPrims);

        const defMat = defaultMaterial();
        let slot = 0;
        opaqueDraws = [];
        blendDraws = [];
        for (let i = 0; i < parsed.nodes.length; i++) {
          const nd = parsed.nodes[i];
          if (nd.mesh < 0 || !meshes[nd.mesh]) continue;
          const useSkin = nd.skin >= 0;
          const drawModel = useSkin ? rootBase : worldMats[i];
          for (const pr of meshes[nd.mesh]) {
            const mat = pr.materialIndex >= 0 && parsed.materials[pr.materialIndex]
              ? parsed.materials[pr.materialIndex]
              : defMat;
            const matBg = pr.materialIndex >= 0 && this.scene.matBindGroups[pr.materialIndex]
              ? this.scene.matBindGroups[pr.materialIndex]
              : this.scene.defaultMatBindGroup;
            const hasNrm = Boolean(this.externalTex.normal || (mat.normalTexture >= 0 && textures[mat.normalTexture]));
            this.writeDrawSlot(slot, drawModel, mat, pr.hasUV, hasNrm, useSkin, mat.satinAmbientHack ? 1.0 : 0.0);

            const sBase = (slot * MAT_STRIDE) / 4;
            this.shadowDrawData.set(M4.mul(lightVP, drawModel), sBase);
            this.shadowDrawData[sBase + 16] = useSkin ? 1.0 : 0.0;

            const q: WgQueuedDraw = { pr, mat, matBg, slot, blend: mat.alphaMode === 'BLEND' };
            if (q.blend) blendDraws.push(q);
            else opaqueDraws.push(q);
            slot++;
          }
        }

        floorSlot = -1;
        if (this.sceneType === 'studio' && this.showFloor) {
          floorSlot = slot++;
          this.writeDrawSlot(floorSlot, M4.ident(), defMat, true, false, false, 2.0);
        }

        device.queue.writeBuffer(this.drawUbo, 0, this.drawData.subarray(0, (slot * MAT_STRIDE) / 4));

        this.scene.cachedDrawSig = drawSig;
        this.scene.cachedModelMats = modelMats;
        this.scene.cachedWorldMats = worldMats;
        this.scene.cachedOpaqueDraws = opaqueDraws;
        this.scene.cachedBlendDraws = blendDraws;
        this.scene.cachedFloorSlot = floorSlot;
        this.scene.cachedSlotCount = slot;
      }

      // Dirty-gated shadow map pass (completely skipped in interior mode; baked once on static models!)
      if (useShadow && (poseSig !== this.lastShadowSig || forcePoseUpdate)) {
        this.lastShadowSig = poseSig;
        needShadowPass = true;
        device.queue.writeBuffer(this.shadowDrawUbo, 0, this.shadowDrawData.subarray(0, (this.scene.cachedSlotCount * MAT_STRIDE) / 4));
      }
    } else if (this.sceneType === 'studio' && this.showFloor) {
      floorSlot = 0;
      this.lightsData.fill(0);
      device.queue.writeBuffer(this.lightsUbo, 0, this.lightsData);
      this.writeDrawSlot(0, M4.ident(), defaultMaterial(), true, false, false, 2.0);
      device.queue.writeBuffer(this.drawUbo, 0, this.drawData.subarray(0, MAT_STRIDE / 4));
    }

    const encoder = device.createCommandEncoder();

    // Pass 0: Hardware depth32float shadow pass (only when pose changed!)
    if (needShadowPass && opaqueDraws.length) {
      const sp = encoder.beginRenderPass({
        colorAttachments: [],
        depthStencilAttachment: {
          view: this.shadowView,
          depthClearValue: 1.0,
          depthLoadOp: 'clear',
          depthStoreOp: 'store',
        },
      });
      sp.setPipeline(core.shadowPipe);
      for (const d of opaqueDraws) {
        sp.setBindGroup(0, this.shadowBg, [d.slot * MAT_STRIDE]);
        sp.setVertexBuffer(0, d.pr.vbo);
        sp.setVertexBuffer(1, d.pr.skinVbo);
        sp.setIndexBuffer(d.pr.ibo, d.pr.indexFormat);
        sp.drawIndexed(d.pr.indexCount);
      }
      sp.end();
    }

    // Main 4x MSAA Render Pass (Early-Z Front-to-Back: Model -> Terrain -> Sky -> Blend/Lines)
    const canvasView = this.ctx.getCurrentTexture().createView();
    const rp = encoder.beginRenderPass({
      colorAttachments: [{
        view: this.msaaView,
        resolveTarget: canvasView,
        clearValue: isInterior ? { r: 0.002, g: 0.004, b: 0.008, a: 1.0 } : { r: 0.06, g: 0.07, b: 0.09, a: 1.0 },
        loadOp: 'clear',
        storeOp: 'discard',
      }],
      depthStencilAttachment: {
        view: this.depthView,
        depthClearValue: 1.0,
        depthLoadOp: 'clear',
        depthStoreOp: 'discard',
      },
    });

    // 1. Opaque Model Primitives
    let lastPipe: GpuAny = null;
    rp.setBindGroup(0, this.frameBg);
    for (const d of opaqueDraws) {
      const pipe = d.mat.doubleSided ? core.modelOpaqueDoublePipe : core.modelOpaqueCullPipe;
      if (pipe !== lastPipe) { rp.setPipeline(pipe); lastPipe = pipe; }
      rp.setBindGroup(1, this.drawBg, [d.slot * MAT_STRIDE]);
      rp.setBindGroup(2, d.matBg);
      rp.setVertexBuffer(0, d.pr.vbo);
      rp.setVertexBuffer(1, d.pr.skinVbo);
      rp.setIndexBuffer(d.pr.ibo, d.pr.indexFormat);
      rp.drawIndexed(d.pr.indexCount);
    }

    // 2. Opaque Terrain / Ocean / Seabed / Studio Floor
    if (this.sceneType === 'ground' || this.sceneType === 'seabed' || this.sceneType === 'ocean') {
      const terr = this.getTerrainGpu(this.sceneType);
      rp.setPipeline(core.terrainPipe);
      rp.setBindGroup(0, this.frameBg);
      rp.setVertexBuffer(0, terr.vbo);
      rp.setIndexBuffer(terr.ibo, 'uint16');
      rp.drawIndexed(terr.count);
    } else if (floorSlot >= 0) {
      rp.setPipeline(core.modelOpaqueDoublePipe);
      rp.setBindGroup(0, this.frameBg);
      rp.setBindGroup(1, this.drawBg, [floorSlot * MAT_STRIDE]);
      rp.setBindGroup(2, this.floorMatBg);
      rp.setVertexBuffer(0, this.floorVbo);
      rp.setVertexBuffer(1, this.dummySkinVbo);
      rp.setIndexBuffer(this.floorIbo, 'uint16');
      rp.drawIndexed(6);
    }

    // 3. Fullscreen Sky at z=1.0 with Early-Z less-equal rejection
    rp.setPipeline(core.skyPipe);
    rp.setBindGroup(0, this.skyBg);
    rp.draw(3);

    // 4. Transparent BLEND primitives
    if (blendDraws.length) {
      lastPipe = null;
      rp.setBindGroup(0, this.frameBg);
      for (const d of blendDraws) {
        const pipe = d.mat.doubleSided ? core.modelBlendDoublePipe : core.modelBlendCullPipe;
        if (pipe !== lastPipe) { rp.setPipeline(pipe); lastPipe = pipe; }
        rp.setBindGroup(1, this.drawBg, [d.slot * MAT_STRIDE]);
        rp.setBindGroup(2, d.matBg);
        rp.setVertexBuffer(0, d.pr.vbo);
        rp.setVertexBuffer(1, d.pr.skinVbo);
        rp.setIndexBuffer(d.pr.ibo, d.pr.indexFormat);
        rp.drawIndexed(d.pr.indexCount);
      }
    }

    // 5. Optional 3D Skeleton Bone & Muzzle Debug Lines
    if (this.scene && (this.showMuzzles || this.showBones) && this.scene.rig.hasSkin) {
      const lineVerts = this.buildRigLineVerts(this.scene.parsed, this.scene.rig, worldMats);
      if (lineVerts.length > 0) {
        if (lineVerts.byteLength > this.lineVboCap) {
          this.lineVbo.destroy();
          this.lineVboCap = lineVerts.byteLength * 2;
          this.lineVbo = device.createBuffer({ size: this.lineVboCap, usage: GPUBufferUsageFlags.VERTEX | GPUBufferUsageFlags.COPY_DST });
        }
        device.queue.writeBuffer(this.lineUbo, 0, vp);
        device.queue.writeBuffer(this.lineVbo, 0, lineVerts);
        rp.setPipeline(core.linePipe);
        rp.setBindGroup(0, this.lineBg);
        rp.setVertexBuffer(0, this.lineVbo);
        rp.draw(lineVerts.length / 6);
      }
    }

    rp.end();
    device.queue.submit([encoder.finish()]);
  }

  private buildRigLineVerts(parsed: ParsedGlb, rig: RigInfo, worldMats: Float32Array[]): Float32Array {
    const verts: number[] = [];
    const pushSeg = (a: Vec3, b: Vec3, r: number, g: number, bl: number) => {
      verts.push(a[0], a[1], a[2], r, g, bl, b[0], b[1], b[2], r, g, bl);
    };
    if (this.showBones) {
      for (const bone of rig.bones) {
        const pos = parsed.nodeIndexToPos.get(bone.nodeIndex);
        if (pos === undefined) continue;
        const p = M4.transformPoint(worldMats[pos], 0, 0, 0);
        const s = 0.045;
        pushSeg([p[0] - s, p[1], p[2]], [p[0] + s, p[1], p[2]], 0.30, 0.86, 1.0);
        pushSeg([p[0], p[1] - s, p[2]], [p[0], p[1] + s, p[2]], 0.30, 0.86, 1.0);
        pushSeg([p[0], p[1], p[2] - s], [p[0], p[1], p[2] + s], 0.30, 0.86, 1.0);
        if (bone.parentNodeIndex >= 0) {
          const pPos = parsed.nodeIndexToPos.get(bone.parentNodeIndex);
          if (pPos !== undefined) pushSeg(M4.transformPoint(worldMats[pPos], 0, 0, 0), p, 0.22, 0.72, 0.95);
        }
      }
    }
    if (this.showMuzzles) {
      for (const mNodeIdx of rig.muzzleNodes) {
        const pos = parsed.nodeIndexToPos.get(mNodeIdx);
        if (pos === undefined) continue;
        const wm = worldMats[pos];
        const o = M4.transformPoint(wm, 0, 0, 0);
        pushSeg(o, M4.transformPoint(wm, 0, 0, 0.75), 1.0, 0.52, 0.14);
        pushSeg(M4.transformPoint(wm, -0.07, 0, 0), M4.transformPoint(wm, 0.07, 0, 0), 1.0, 0.80, 0.28);
        pushSeg(M4.transformPoint(wm, 0, -0.07, 0), M4.transformPoint(wm, 0, 0.07, 0), 1.0, 0.80, 0.28);
      }
    }
    return new Float32Array(verts);
  }

  public destroy(): void {
    if (this.destroyed) return;
    this.destroyed = true;
    this.isRunning = false;
    if (this.rafId) { cancelAnimationFrame(this.rafId); this.rafId = 0; }
    if (this.wheelIdleTimer) { clearTimeout(this.wheelIdleTimer); this.wheelIdleTimer = 0; }
    this.io?.disconnect();
    this.ro?.disconnect();
    document.removeEventListener('visibilitychange', this.onVisChange);
    this.canvas.removeEventListener('pointerdown', this.onPointerDown);
    this.canvas.removeEventListener('pointermove', this.onPointerMove);
    this.canvas.removeEventListener('pointerup', this.onPointerUp);
    this.canvas.removeEventListener('pointercancel', this.onPointerUp);
    this.canvas.removeEventListener('wheel', this.onWheel);
    this.canvas.removeEventListener('dblclick', this.onDblClick);
    this.canvas.removeEventListener('contextmenu', this.onContextMenu);

    this.disposeScene();
    for (const tx of Object.values(this.externalTex)) tx?.tex.destroy();
    this.externalTex = {};
    this.msaaTex?.destroy();
    this.depthTex?.destroy();
    this.shadowTex?.destroy();
    this.frameUbo?.destroy();
    this.lightsUbo?.destroy();
    this.jointUbo?.destroy();
    this.skyUbo?.destroy();
    this.lineUbo?.destroy();
    this.lineVbo?.destroy();
    this.drawUbo?.destroy();
    this.shadowDrawUbo?.destroy();
    this.dummySkinVbo?.destroy();
    this.floorVbo?.destroy();
    this.floorIbo?.destroy();
    for (const t of this.terrainCache.values()) {
      t.vbo.destroy();
      t.ibo.destroy();
    }
    this.terrainCache.clear();
    try { this.ctx.unconfigure?.(); } catch { /* ignore */ }
  }
}
