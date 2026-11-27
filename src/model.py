"""正式运行时 ECGNet：兼容现有单导联权重的双通道融合模型。"""
from __future__ import annotations

import torch
import torch.nn as nn
from pathlib import Path

from . import config as C

CAM_LAYER_NAME = "conv_block4"


class ECGNet(nn.Module):
    def __init__(self, n_classes: int = len(C.AAMI_CLASSES), dropout: float = 0.4):
        super().__init__()

        def block(in_ch, out_ch, kernel):
            return nn.Sequential(
                nn.Conv1d(in_ch, out_ch, kernel, padding=kernel // 2),
                nn.BatchNorm1d(out_ch),
                nn.ReLU(inplace=True),
                nn.MaxPool1d(2),
            )

        self.lead_fusion = nn.Conv1d(C.INPUT_CHANNELS, 1, kernel_size=1, bias=False)
        nn.init.constant_(self.lead_fusion.weight, 1.0 / C.INPUT_CHANNELS)
        self.conv_block1 = block(1, 32, 7)
        self.conv_block2 = block(32, 64, 5)
        self.conv_block3 = block(64, 128, 5)
        self.conv_block4 = nn.Sequential(
            nn.Conv1d(128, 128, 3, padding=1),
            nn.BatchNorm1d(128),
            nn.ReLU(inplace=True),
        )
        self.pool_avg = nn.AdaptiveAvgPool1d(1)
        self.pool_max = nn.AdaptiveMaxPool1d(1)
        self.rr_mlp = nn.Sequential(
            nn.Linear(C.RR_DIM, 16),
            nn.ReLU(inplace=True),
            nn.BatchNorm1d(16),
        )
        self.dropout = nn.Dropout(dropout)
        self.fc = nn.Linear(256 + 16, n_classes)

    def forward(self, x: torch.Tensor, rr: torch.Tensor | None = None) -> torch.Tensor:
        if x.shape[1] == 1:
            x = x.repeat(1, C.INPUT_CHANNELS, 1)
        x = self.lead_fusion(x)
        x = self.conv_block1(x)
        x = self.conv_block2(x)
        x = self.conv_block3(x)
        x = self.conv_block4(x)
        x = torch.cat([self.pool_avg(x).squeeze(-1), self.pool_max(x).squeeze(-1)], dim=1)
        if rr is None:
            rr = torch.zeros(x.shape[0], C.RR_DIM, device=x.device, dtype=x.dtype)
        return self.fc(self.dropout(torch.cat([x, self.rr_mlp(rr)], dim=1)))

    def count_params(self) -> int:
        return sum(p.numel() for p in self.parameters() if p.requires_grad)


def build_model(**kwargs) -> ECGNet:
    return ECGNet(**kwargs)


def load_model_weights(net: nn.Module, path: str | Path, *, max_missing: int = 12) -> nn.Module:
    """统一加载运行时与测试使用的 checkpoint 兼容逻辑。"""
    checkpoint = torch.load(path, map_location="cpu")
    state = checkpoint.get("state_dict", checkpoint.get("model_state", checkpoint)) if isinstance(checkpoint, dict) else checkpoint
    if not isinstance(state, dict):
        raise ValueError("模型文件不包含 state_dict")
    missing, _unexpected = net.load_state_dict(state, strict=False)
    if len(missing) > max_missing:
        raise ValueError(f"模型与当前运行时结构不兼容，缺少 {len(missing)} 个参数")
    return net


if __name__ == "__main__":
    C.force_utf8_stdout()
    net = build_model()
    dummy = torch.randn(4, C.INPUT_CHANNELS, C.BEAT_LEN)
    print(f"参数量: {net.count_params():,}")
    print(f"输出: {tuple(net(dummy).shape)}")
