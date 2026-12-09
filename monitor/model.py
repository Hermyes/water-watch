import numpy as np

from .catalog import weights

WINDOW = 512
STRIDE = 256


def reflectance(dn: np.ndarray, scale: float, offset: float) -> np.ndarray:
    return dn.astype(np.float32) * np.float32(scale) + np.float32(offset)


class WaterModel:
    def __init__(self):
        import torch
        from segmentation_models_pytorch import UnetPlusPlus

        torch.set_num_threads(min(4, torch.get_num_threads()))
        self.torch = torch
        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self.net = UnetPlusPlus(
            encoder_name="efficientnet-b4", encoder_weights=None, in_channels=6, classes=2,
        )
        state = torch.load(weights(), map_location="cpu", weights_only=True)
        if "state_dict" in state:
            state = state["state_dict"]
        keys = self.net.state_dict()
        for prefix in ("", "model.", "module.", "net."):
            candidate = {key.removeprefix(prefix): value for key, value in state.items()}
            if set(keys) <= set(candidate):
                self.net.load_state_dict({key: candidate[key] for key in keys})
                break
        else:
            self.net.load_state_dict(state)
        self.net.eval().to(self.device)

    def water(self, values: np.ndarray, valid: np.ndarray) -> np.ndarray:
        """Segment a six-band legacy reflectance raster, scaled to DN × 10,000."""
        if values.shape[0] != 6 or values.shape[1:] != valid.shape:
            raise ValueError("Ожидаются шесть спектральных каналов и маска той же формы.")
        torch = self.torch
        rows, cols = valid.shape
        accum = np.zeros(valid.shape, dtype=np.float32)
        count = np.zeros(valid.shape, dtype=np.uint8)
        columns = range(0, max(1, cols - WINDOW + STRIDE), STRIDE)
        for y in range(0, max(1, rows - WINDOW + STRIDE), STRIDE):
            batch, locations = [], []
            for x in columns:
                h, w = min(WINDOW, rows - y), min(WINDOW, cols - x)
                if not valid[y:y+h, x:x+w].any():
                    continue
                window = np.zeros((6, WINDOW, WINDOW), dtype=np.float32)
                window[:, :h, :w] = values[:, y:y+h, x:x+w]
                if window.max() > 1:
                    window /= 255
                batch.append(window)
                locations.append((y, x, h, w))
                if len(batch) == 2:
                    self._accumulate(batch, locations, accum, count)
                    batch, locations = [], []
            if batch:
                self._accumulate(batch, locations, accum, count)
        mask = np.full(valid.shape, 255, dtype=np.uint8)
        mask[valid] = (2 * accum[valid] > count[valid]).astype(np.uint8)
        return mask

    def _accumulate(self, batch, locations, accum, count):
        torch = self.torch
        inputs = torch.from_numpy(np.stack(batch)).to(self.device)
        with torch.inference_mode():
            predicted = torch.softmax(self.net(inputs), dim=1)[:, 1].cpu().numpy()
        for output, (y, x, h, w) in zip(predicted, locations, strict=True):
            accum[y:y+h, x:x+w] += output[:h, :w]
            count[y:y+h, x:x+w] += 1
