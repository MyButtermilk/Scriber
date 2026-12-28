/** Don't allocate supersampling buffers above this pixel budget. */
const MAX_SAMPLES = 2_500_000;

/**
 * One visible canvas at display resolution. The browser may sample a larger
 * canvas at an arbitrary fractional offset when compositing the page. A thin
 * stroke can then miss an entire row of display pixels. Resolve the coverage
 * here, before layout or scrolling can shift that sampling grid.
 */
export class SignRaster {
  private readonly layers: CanvasRenderingContext2D[] = [];

  constructor(canvas: HTMLCanvasElement) {
    // WebView2 can turn a desynchronized canvas into an opaque rectangle.
    const display = canvas.getContext("2d", { alpha: true });
    if (display) this.layers.push(display);
  }

  get context() {
    return this.layers.at(-1);
  }

  /** Reuse the detached drawing buffers across frames and resizes. */
  resize(width: number, height: number) {
    if (!this.layers.length) return;
    let count = 0;
    while (count < 3) {
      if (!this.layers[count]) {
        const next = document.createElement("canvas").getContext("2d");
        if (!next) break;
        this.layers.push(next);
      }
      const { canvas } = this.layers[count++];
      if (canvas.width !== width) canvas.width = width;
      if (canvas.height !== height) canvas.height = height;
      if (width * height * 4 > MAX_SAMPLES) break;
      width *= 2;
      height *= 2;
    }
    this.layers.length = count;
  }

  /** Each exact 2:1 bilinear reduction averages a whole 2 × 2 block. A
   * single 4:1 draw can skip samples even with high-quality smoothing. */
  present() {
    for (let i = this.layers.length - 2; i >= 0; i--) {
      const target = this.layers[i];
      target.globalCompositeOperation = "copy";
      target.imageSmoothingEnabled = true;
      target.drawImage(this.layers[i + 1].canvas, 0, 0, target.canvas.width, target.canvas.height);
    }
  }
}
