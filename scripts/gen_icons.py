"""从设计稿 SVG 路径生成白色透明 PNG 图标(运行时按主题色染色).

设计稿来源: ly-oa-preview.html 中的 SVG 定义, viewBox 0 0 24 24.
生成的图标为白色描边 + 透明背景, 代码里用 PIL 按需要的颜色染色后转 PhotoImage.
"""
from __future__ import annotations

from pathlib import Path

from svgelements import SVG, Path as SvgPath, Rect, Circle, Ellipse, Line, Polygon, Polyline

HERE = Path(__file__).resolve().parent
OUT = HERE.parent / "src" / "assets" / "icons"
OUT.mkdir(parents=True, exist_ok=True)

# 设计稿 SVG 图标(name -> 完整 <svg> 片段). 统一白色描边, fill=none, 圆头圆角.
# 只保留形状定义, stroke/stroke-width 在渲染时统一指定, 保证风格一致.
SVG_ICONS: dict[str, str] = {
    # 左侧导航
    "dashboard": '<svg viewBox="0 0 24 24"><rect x="3" y="3" width="7.5" height="7.5" rx="1.5"/><rect x="13.5" y="3" width="7.5" height="7.5" rx="1.5"/><rect x="3" y="13.5" width="7.5" height="7.5" rx="1.5"/><rect x="13.5" y="13.5" width="7.5" height="7.5" rx="1.5"/></svg>',
    "photos": '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9" r="1.6"/><path d="M21 16l-5-5-6 6-3-3-4 4"/></svg>',
    "logs": '<svg viewBox="0 0 24 24"><path d="M6 3h9l4 4v14H6z"/><path d="M15 3v4h4"/><path d="M9 12h7M9 16h7"/></svg>',
    "settings": '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M19.1 4.9L17 7M7 17l-2.1 2.1"/></svg>',
    # 顶栏 / 通用
    "bell": '<svg viewBox="0 0 24 24"><path d="M18 9a6 6 0 10-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9"/><path d="M10 21h4"/></svg>',
    "check": '<svg viewBox="0 0 24 24"><path d="M6 12.5l4 4 8-9"/></svg>',
    "clock": '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/></svg>',
    "folder": '<svg viewBox="0 0 24 24"><path d="M3 21V8l9-5 9 5v13"/><path d="M3 21h18M9 21v-6h6v6"/></svg>',
    "play": '<svg viewBox="0 0 24 24"><path d="M8 5l11 7-11 7V5z"/></svg>',
    "download": '<svg viewBox="0 0 24 24"><path d="M12 3v12M7 11l5 5 5-5M4 21h16"/></svg>',
    "calendar": '<svg viewBox="0 0 24 24"><rect x="3.5" y="5" width="17" height="15.5" rx="2"/><path d="M3.5 9.5h17M8 3.5v3.5M16 3.5v3.5"/></svg>',
    "chevron": '<svg viewBox="0 0 24 24"><path d="M9 6l6 6-6 6"/></svg>',
    # KPI 卡片专用(精确还原设计稿)
    "kpi_wait": '<svg viewBox="0 0 24 24"><rect x="3.5" y="4.5" width="17" height="15" rx="2"/><path d="M3.5 9h17"/></svg>',
    "check_circle": '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M8 12.5l2.5 2.5L16 9"/></svg>',
    # 照片整理页相关(设计稿未提供, 用同风格补齐)
    "bolt": '<svg viewBox="0 0 24 24"><path d="M13 2L5 13h6l-1 9 8-11h-6z"/></svg>',
    "plus": '<svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>',
    "rename": '<svg viewBox="0 0 24 24"><path d="M4 20h4L20 8l-4-4L4 16v4z"/><path d="M14 6l4 4"/></svg>',
    "trash": '<svg viewBox="0 0 24 24"><path d="M5 7h14M9 7V4h6v3M7 7l1 14h8l1-14"/></svg>',
    "eye": '<svg viewBox="0 0 24 24"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>',
    "arrow": '<svg viewBox="0 0 24 24"><path d="M4 12h16M14 6l6 6-6 6"/></svg>',
    "help": '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M9.5 9a2.5 2.5 0 015 0c0 2-2.5 2-2.5 4M12 17h.01"/></svg>',
}

SCALE = 6  # 放大倍数, 生成高清图标后再缩小, 抗锯齿更平滑
SIZE = 24 * SCALE


def render(svg_str: str, out: Path) -> None:
    import io

    from PIL import Image, ImageDraw

    svg = SVG.parse(io.BytesIO(svg_str.encode("utf-8")))
    img = Image.new("RGBA", (SIZE, SIZE), (255, 255, 255, 0))
    draw = ImageDraw.Draw(img)
    white = (255, 255, 255, 255)
    width = max(1, int(round(1.8 * SCALE)))

    for node in svg:
        # 统一转成 Path 采样, 便于贝塞尔/圆弧精确绘制
        if isinstance(node, (Rect, Circle, Ellipse, Line, Polygon, Polyline)):
            path = SvgPath(node.segments())
        elif isinstance(node, SvgPath):
            path = node
        else:
            continue
        pts = []
        for seg in path.segments():
            for i in range(25):  # 每段采样 25 个点(t: 0→1)
                p = seg.point(i / 24)
                if p is not None:
                    pts.append((float(p.x) * SCALE, float(p.y) * SCALE))
        if len(pts) >= 2:
            draw.line(pts, fill=white, width=width, joint="curve")
        # 圆头端点
        r = width / 2
        for x, y in (pts[0], pts[-1]) if pts else ():
            draw.ellipse((x - r, y - r, x + r, y + r), fill=white)

    img.save(out)


if __name__ == "__main__":
    for name, svg_str in SVG_ICONS.items():
        render(svg_str, OUT / f"{name}.png")
    print(f"已生成 {len(SVG_ICONS)} 个图标 → {OUT}")
