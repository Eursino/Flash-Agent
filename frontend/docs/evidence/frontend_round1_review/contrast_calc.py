def lum(h):
    h = h.lstrip('#')
    r, g, b = [int(h[i:i+2], 16)/255 for i in (0, 2, 4)]
    f = lambda c: c/12.92 if c <= 0.03928 else ((c+0.055)/1.055)**2.4
    return 0.2126*f(r) + 0.7152*f(g) + 0.0722*f(b)


def cr(a, b):
    L1, L2 = sorted([lum(a), lum(b)], reverse=True)
    return (L1+0.05)/(L2+0.05)


pairs = [
    ("#334155", "#ffffff", "menu normal"),
    ("#334155", "#f1f5f9", "menu hover"),
    ("#1d4ed8", "#eff6ff", "menu active"),
    ("#1e293b", "#ffffff", "brand"),
    ("#475569", "#ffffff", "secondary on white"),
    ("#475569", "#f1f5f9", "secondary on page"),
    ("#b91c1c", "#ffffff", "danger"),
    ("#b45309", "#ffffff", "warning"),
    ("#15803d", "#ffffff", "success"),
    ("#2563eb", "#ffffff", "primary"),
    ("#2563eb", "#ecf5ff", "primary on light-9"),
    ("#15803d", "#f0f9eb", "success on light-9"),
    ("#b45309", "#fdf6ec", "warning on light-9"),
    ("#b91c1c", "#fef0f0", "danger on light-9"),
    ("#475569", "#f4f4f5", "info on light-9"),
    ("#a8abb2", "#ffffff", "EP placeholder (exempt)"),
]
for fg, bg, label in pairs:
    print(f"{label:26s} {fg} on {bg}: {cr(fg, bg):.2f}")
