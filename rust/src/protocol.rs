//! Protocol v1. The Python compatibility suite checks these values.
pub const DD_PROTO_VERSION: u8 = 1;
pub const DD_DEFAULT_PORT: u16 = 47800;
pub const DD_HEADER_SIZE: usize = 8;
pub const DD_MSG_HELLO: u8 = 1;
pub const DD_MSG_VIDEO_CONFIG: u8 = 2;
pub const DD_MSG_VIDEO_FRAME: u8 = 3;
pub const DD_MSG_PING: u8 = 4;
pub const DD_MSG_PONG: u8 = 5;
pub const DD_MSG_STATUS: u8 = 6;
pub const DD_MSG_BYE: u8 = 7;
pub const DD_MSG_INPUT: u8 = 8;
pub const DD_MSG_STATS: u8 = 9;
pub const DD_MSG_REQUEST_IDR: u8 = 10;
pub const DD_FLAG_KEYFRAME: u8 = 0x01;
pub const DD_VIDEO_CONFIG_FIXED: usize = 16;
pub const DD_CODEC_H264: u8 = 1;
pub const DD_VIDEO_FRAME_FIXED: usize = 16;
pub const DD_PING_SIZE: usize = 24;
pub const DD_PONG_SIZE: usize = 24;
pub const DD_INPUT_EVENT_SIZE: usize = 12;
pub const DD_IN_TOUCH_DOWN: u8 = 1;
pub const DD_IN_TOUCH_MOVE: u8 = 2;
pub const DD_IN_TOUCH_UP: u8 = 3;
pub const DD_IN_TOUCH_CANCEL: u8 = 4;
pub const DD_IN_MOUSE_ABS: u8 = 5;
pub const DD_IN_MOUSE_REL: u8 = 6;
pub const DD_IN_MOUSE_BUTTON: u8 = 7;
pub const DD_IN_MOUSE_WHEEL: u8 = 8;
pub const DD_IN_KEY: u8 = 9;
pub const DD_DISCOVERY_PROBE: &str = "DECKDISPLAY?1";
pub const DD_DISCOVERY_REPLY: &str = "DECKDISPLAY!1";

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wire_constants_match_v1_contract() {
        assert_eq!(DD_PROTO_VERSION, 1);
        assert_eq!(DD_DEFAULT_PORT, 47800);
        assert_eq!(DD_HEADER_SIZE, 8);
        assert_eq!(DD_VIDEO_CONFIG_FIXED, 16);
        assert_eq!(DD_VIDEO_FRAME_FIXED, 16);
        assert_eq!(DD_PING_SIZE, 24);
        assert_eq!(DD_PONG_SIZE, 24);
        assert_eq!(DD_INPUT_EVENT_SIZE, 12);
        assert_eq!(DD_CODEC_H264, 1);
        assert_eq!(DD_FLAG_KEYFRAME, 0x01);
        assert_eq!(DD_DISCOVERY_PROBE, "DECKDISPLAY?1");
        assert_eq!(DD_DISCOVERY_REPLY, "DECKDISPLAY!1");
    }

    #[test]
    fn message_and_input_ids_are_distinct_and_nonzero() {
        let msgs = [
            DD_MSG_HELLO,
            DD_MSG_VIDEO_CONFIG,
            DD_MSG_VIDEO_FRAME,
            DD_MSG_PING,
            DD_MSG_PONG,
            DD_MSG_STATUS,
            DD_MSG_BYE,
            DD_MSG_INPUT,
            DD_MSG_STATS,
            DD_MSG_REQUEST_IDR,
        ];
        for (i, &a) in msgs.iter().enumerate() {
            assert_ne!(a, 0);
            assert!(msgs[i + 1..].iter().all(|&b| b != a));
        }
        let inputs = [
            DD_IN_TOUCH_DOWN,
            DD_IN_TOUCH_MOVE,
            DD_IN_TOUCH_UP,
            DD_IN_TOUCH_CANCEL,
            DD_IN_MOUSE_ABS,
            DD_IN_MOUSE_REL,
            DD_IN_MOUSE_BUTTON,
            DD_IN_MOUSE_WHEEL,
            DD_IN_KEY,
        ];
        for (i, &a) in inputs.iter().enumerate() {
            assert_ne!(a, 0);
            assert!(inputs[i + 1..].iter().all(|&b| b != a));
        }
    }
}
