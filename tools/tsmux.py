"""Minimal MPEG-TS muxer for the dummy phone's LPCM mode: PAT, PMT, H.264
(stream type 0x1B) and Wi-Fi Display LPCM audio as Android's source sends it:
stream type 0x83, PES private stream 1, a 4-byte LPCM header (sub-stream 0xA0,
6 frames, 16-bit / 48 kHz / stereo = 0x11) and big-endian samples."""
import struct


def crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 \
                else (crc << 1) & 0xFFFFFFFF
    return crc


class TsMux:
    PMT_PID, VIDEO_PID, AUDIO_PID = 0x100, 0x1011, 0x1100
    LPCM_HEADER = bytes([0xA0, 0x06, 0x00, 0x11])

    def __init__(self):
        self.cc = {}
        self.streams = [(0x1B, self.VIDEO_PID), (0x83, self.AUDIO_PID)]

    def _packets(self, pid, payload, pcr=None):
        out, first = [], True
        while payload or first:
            af = b""
            if first and pcr is not None:  # PCR in the adaptation field (base, 90 kHz)
                af = bytes([0x10]) + struct.pack(">IH", (pcr >> 1) & 0xFFFFFFFF,
                                                 ((pcr & 1) << 15) | 0x7E00)
            room = 184 - (1 + len(af) if af else 0)
            chunk, payload = payload[:room], payload[room:]
            if len(chunk) < room or af:
                need = 184 - len(chunk)            # bytes for the adaptation field
                if need == 1:
                    adapt = b"\x00"
                else:
                    flags = af[:1] or b"\x00"
                    body = af[1:]
                    adapt = bytes([need - 1]) + flags + body + b"\xff" * (need - 2 - len(body))
            else:
                adapt = b""
            cc = self.cc.get(pid, 0)
            self.cc[pid] = (cc + 1) & 0xF
            hdr = struct.pack(">BHB", 0x47, (0x4000 if first else 0) | pid,
                              (0x30 if adapt else 0x10) | cc)
            pkt = hdr + adapt + chunk
            assert len(pkt) == 188, len(pkt)
            out.append(pkt)
            first = False
        return out

    def _section(self, table_id, ext, body):
        sec = struct.pack(">BHHBBB", table_id, 0xB000 | (len(body) + 9), ext, 0xC1, 0, 0) + body
        return b"\x00" + sec + struct.pack(">I", crc32_mpeg(sec))

    def psi(self):
        pat = self._section(0x00, 1, struct.pack(">HH", 1, 0xE000 | self.PMT_PID))
        es = b"".join(struct.pack(">BHH", st, 0xE000 | pid, 0xF000) for st, pid in self.streams)
        pmt = self._section(0x02, 1, struct.pack(">HH", 0xE000 | self.VIDEO_PID, 0xF000) + es)
        return self._packets(0, pat) + self._packets(self.PMT_PID, pmt)

    @staticmethod
    def _pes(stream_id, pts, data):
        p = pts & ((1 << 33) - 1)
        ptsb = bytes([0x21 | ((p >> 29) & 0x0E), (p >> 22) & 0xFF, 0x01 | ((p >> 14) & 0xFE),
                      (p >> 7) & 0xFF, 0x01 | ((p << 1) & 0xFE)])
        hdr = bytes([0x80, 0x80, 5]) + ptsb
        n = len(hdr) + len(data)
        length = n if (n < 65536 and stream_id != 0xE0) else 0
        return b"\x00\x00\x01" + bytes([stream_id]) + struct.pack(">H", length) + hdr + data

    def video(self, pts, access_unit, pcr):
        return self._packets(self.VIDEO_PID, self._pes(0xE0, pts, access_unit), pcr=pcr)

    def lpcm(self, pts, pcm_be):
        return self._packets(self.AUDIO_PID, self._pes(0xBD, pts, self.LPCM_HEADER + pcm_be))
