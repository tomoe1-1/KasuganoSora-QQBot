"""纯 Pillow 实现的 Q 弹果冻动图渲染引擎。

不依赖外部缺失的 Qtan/jelly.py，也无需 numpy/scipy：
利用 Pillow 内置 C 加速的 Image.Transform.MESH 对图像做水平条带网格变形，
实现底部锚定、顶部相位滞后的果冻揉捏回弹动画，导出循环 GIF。
"""

from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageOps


def _render_jelly_frame(
    img: Image.Image,
    canvas_size: int,
    scale_x: float,
    scale_y: float,
    shear_top: float = 0.0,
    lift_y: float = 0.0,
    strips: int = 16,
) -> Image.Image:
    """使用 MESH 变形渲染单帧果冻形变，底部锚定、顶部带弹性横摆。"""
    iw, ih = img.size
    cx = canvas_size / 2.0
    # 留出底部边距与顶部拉伸空间
    base_y = canvas_size * 0.90 - lift_y

    mesh: list[tuple[tuple[int, int, int, int], tuple[float, ...]]] = []
    # 构建从目标矩形到源四边形的反向映射
    target_h = ih * scale_y
    target_top = base_y - target_h

    # 按目标图像的水平切片划分，保证无缝覆盖
    for i in range(strips):
        u0 = i / strips  # 0=顶部, 1=底部
        u1 = (i + 1) / strips

        # 目标 y 坐标
        dy0 = target_top + target_h * u0
        dy1 = target_top + target_h * u1

        # 顶部摆动更明显，底部锚定不动（二次缓动）
        wobble0 = shear_top * ((1.0 - u0) ** 1.6)
        wobble1 = shear_top * ((1.0 - u1) ** 1.6)

        # 中段微鼓的果冻饱满感
        bulge0 = 1.0 + (scale_x - 1.0) * (0.75 + 0.50 * math.sin(u0 * math.pi))
        bulge1 = 1.0 + (scale_x - 1.0) * (0.75 + 0.50 * math.sin(u1 * math.pi))

        half_w0 = (iw * bulge0) / 2.0
        half_w1 = (iw * bulge1) / 2.0

        # 目标条带覆盖整个画布宽度，但映射只在图像水平范围内准确；
        # 因此将目标 bbox 限制在该条带包围盒内
        left_x = int(math.floor(min(cx - half_w0 + wobble0, cx - half_w1 + wobble1)))
        right_x = int(math.ceil(max(cx + half_w0 + wobble0, cx + half_w1 + wobble1)))
        top_y = int(math.floor(dy0))
        bot_y = int(math.ceil(dy1))
        if right_x <= left_x or bot_y <= top_y:
            continue

        # 目标 bbox 四角映射到源图坐标 (ul, ll, lr, ur)
        # 在源图中，条带纵坐标为 [ih*u0, ih*u1]
        sy0 = ih * u0
        sy1 = ih * u1

        def map_x(dx: float, half_w: float, wobble: float) -> float:
            if half_w <= 1e-3:
                return iw / 2.0
            rel = (dx - (cx + wobble)) / half_w  # [-1, 1]
            return (rel * 0.5 + 0.5) * iw

        sx_ul = map_x(left_x, half_w0, wobble0)
        sx_ur = map_x(right_x, half_w0, wobble0)
        sx_ll = map_x(left_x, half_w1, wobble1)
        sx_lr = map_x(right_x, half_w1, wobble1)

        bbox = (left_x, top_y, right_x, bot_y)
        quad = (sx_ul, sy0, sx_ll, sy1, sx_lr, sy1, sx_ur, sy0)
        mesh.append((bbox, quad))

    deformed = img.transform(
        (canvas_size, canvas_size),
        Image.Transform.MESH,
        mesh,
        resample=Image.Resampling.BICUBIC,
    )
    return deformed


def render_jelly_gif(
    source: Path,
    output: Path,
    *,
    model: str = "classic",
    size: int = 400,
    fps: int = 25,
    frames_count: int = 22,
) -> Path:
    """将静态图片揉成果冻动画并导出为循环 GIF。"""
    output.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(source) as raw:
        raw = ImageOps.exif_transpose(raw)
        if getattr(raw, "is_animated", False):
            raw.seek(0)
        rgba = raw.convert("RGBA")

    # 缩放源图到画布安全区（约 64% 大小），确保压扁与拉长都不会裁切边缘
    max_side = int(size * 0.64)
    rgba.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

    frames: list[Image.Image] = []
    bg_color = (255, 255, 255, 255)

    for idx in range(frames_count):
        t = (idx / frames_count) * 2.0 * math.pi  # [0, 2pi) 无缝循环

        if model == "beat":
            # 版本二：双节拍弹跳 + 落地压扁 + 轻微左右摇摆
            phase = (idx / frames_count) * 2.0  # 2 次小跳
            frac = phase % 1.0
            if frac < 0.30:
                # 蓄力压扁
                p = math.sin((frac / 0.30) * math.pi)
                sy = 1.0 - 0.28 * p
                sx = 1.0 + 0.32 * p
                lift = 0.0
            else:
                # 跃起伸展并回落
                air = (frac - 0.30) / 0.70
                hop = math.sin(air * math.pi)
                lift = size * 0.14 * hop
                sy = 1.0 + 0.16 * math.sin(air * 2.0 * math.pi) * 0.7
                sx = 1.0 / max(0.75, sy)
            shear = math.sin(t) * (size * 0.05)
        else:
            # 经典果冻：强揉捏压扁 -> 弹性拉高 -> 二次余震回弹 + 顶部果冻晃动
            wave = math.sin(t) + 0.28 * math.sin(2.0 * t + 0.6)
            sy = 1.0 - 0.24 * wave
            # 近似面积守恒，压扁时横向变宽，拉高时横向变瘦
            sx = 1.0 / max(0.68, min(1.32, sy))
            sx = 1.0 + (sx - 1.0) * 0.92
            shear = math.sin(t - 0.85) * (size * 0.065)
            lift = max(0.0, -wave) * (size * 0.03)

        fg = _render_jelly_frame(rgba, size, sx, sy, shear_top=shear, lift_y=lift)
        canvas = Image.new("RGBA", (size, size), bg_color)
        canvas.alpha_composite(fg)
        paletted = canvas.convert("RGB").quantize(
            colors=128, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.FLOYDSTEINBERG
        )
        frames.append(paletted)

    duration_ms = max(20, int(round(1000 / max(1, fps))))
    frames[0].save(
        output,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=duration_ms,
        loop=0,
        optimize=True,
        disposal=2,
    )
    return output
