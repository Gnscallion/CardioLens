"""双导联 ECGNet：独立导联分支 + 导联注意力 + RR 节律分支。"""
from __future__ import annotations

import torch
import torch.nn as nn

from . import config as C

CAM_LAYER_NAME = "lead1.conv_block4"


class LeadBranch(nn.Module):
    def __init__(self):
        super().__init__()

        def block(in_ch, out_ch, kernel):
            return nn.Sequential(
                nn.Conv1d(in_ch, out_ch, kernel, padding=kernel // 2),
                nn.BatchNorm1d(out_ch),
                nn.ReLU(inplace=True),
                nn.MaxPool1d(2),
            )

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

    def forward(self, x):
        x = self.conv_block1(x)
        x = self.conv_block2(x)
        x = self.conv_block3(x)
        feature_map = self.conv_block4(x)
        feature = torch.cat([self.pool_avg(feature_map).squeeze(-1), self.pool_max(feature_map).squeeze(-1)], dim=1)
        return feature_map, feature


class ECGNet(nn.Module):
    """输入 x=(B,2,252)，每个导联独立提取形态特征，再自适应加权融合。"""

    def __init__(self, n_classes: int = len(C.AAMI_CLASSES), dropout: float = 0.4):
        super().__init__()
        self.lead1 = LeadBranch()
        self.lead2 = LeadBranch()
        self.lead_attention = nn.Sequential(
            nn.Linear(512, 64),
            nn.ReLU(inplace=True),
            nn.Dropout(dropout),
            nn.Linear(64, 2),
        )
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
        _, f1 = self.lead1(x[:, 0:1, :])
        _, f2 = self.lead2(x[:, 1:2, :])
        stacked = torch.stack([f1, f2], dim=1)
        attention_logits = self.lead_attention(torch.cat([f1, f2], dim=1))
        attention = torch.softmax(attention_logits, dim=1).unsqueeze(-1)
        fused = (stacked * attention).sum(dim=1)
        if rr is None:
            rr = torch.zeros(fused.shape[0], C.RR_DIM, device=fused.device, dtype=fused.dtype)
        return self.fc(self.dropout(torch.cat([fused, self.rr_mlp(rr)], dim=1)))

    def count_params(self) -> int:
        return sum(p.numel() for p in self.parameters() if p.requires_grad)


def build_model(**kwargs) -> ECGNet:
    return ECGNet(**kwargs)


if __name__ == "__main__":
    C.force_utf8_stdout()
    net = build_model()
    dummy = torch.randn(4, C.INPUT_CHANNELS, C.BEAT_LEN)
    dummy_rr = torch.rand(4, C.RR_DIM)
    print(f"参数量: {net.count_params():,}")
    print(f"输入 {tuple(dummy.shape)} + {tuple(dummy_rr.shape)} -> 输出 {tuple(net(dummy, dummy_rr).shape)}")
