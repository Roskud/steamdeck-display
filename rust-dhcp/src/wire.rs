use std::net::Ipv4Addr;

const COOKIE: [u8; 4] = [99, 130, 83, 99];
const LEASE_SECONDS: u32 = 12 * 3600;

#[derive(Clone, Copy)]
pub struct Config {
    pub server: Ipv4Addr,
    pub client: Ipv4Addr,
    pub netmask: Ipv4Addr,
}

pub struct Reply {
    pub packet: Vec<u8>,
    pub lease: Option<String>,
}

pub fn reply(request: &[u8], cfg: Config) -> Option<Reply> {
    if request.len() < 240 || request[0] != 1 || request[236..240] != COOKIE {
        return None;
    }
    let mut options = [None; 256];
    let mut rest = &request[240..];
    while let Some((&code, next)) = rest.split_first() {
        rest = next;
        match code {
            0 => continue,
            255 => break,
            _ => {}
        }
        let (&len, values) = rest.split_first()?;
        let (value, next) = values.split_at_checked(len as usize)?;
        options[code as usize] = Some(value);
        rest = next;
    }

    let server = cfg.server.octets();
    let client = cfg.client.octets();
    if options[54].is_some_and(|id| id != server) {
        return None;
    }
    let kind = *options[53]?.first()?;
    let ciaddr = &request[12..16];
    let response = match kind {
        1 => 2, // DISCOVER -> OFFER
        3 => {
            let wanted = options[50].unwrap_or(ciaddr);
            if wanted == client || wanted == [0; 4] {
                5
            } else {
                6
            }
        }
        8 => 5, // INFORM -> ACK without address or lease options
        _ => return None,
    };

    let mut packet = vec![0; 240];
    packet[0] = 2;
    packet[1..3].copy_from_slice(&request[1..3]);
    packet[4..8].copy_from_slice(&request[4..8]);
    packet[10..12].copy_from_slice(&request[10..12]);
    if kind == 8 {
        packet[12..16].copy_from_slice(ciaddr);
    } else if response != 6 {
        packet[16..20].copy_from_slice(&client);
    }
    packet[20..24].copy_from_slice(&server);
    packet[28..44].copy_from_slice(&request[28..44]);
    packet[236..240].copy_from_slice(&COOKIE);

    packet.extend_from_slice(&[53, 1, response, 54, 4]);
    packet.extend_from_slice(&server);
    if response != 6 {
        packet.extend_from_slice(&[1, 4]);
        packet.extend_from_slice(&cfg.netmask.octets());
        if kind != 8 {
            for (option, value) in [
                (51, LEASE_SECONDS),
                (58, LEASE_SECONDS / 2),
                (59, LEASE_SECONDS * 7 / 8),
            ] {
                packet.extend_from_slice(&[option, 4]);
                packet.extend_from_slice(&value.to_be_bytes());
            }
        }
    }
    packet.push(255);
    packet.resize(300, 0);

    let lease = if kind == 3 && response == 5 {
        let mac = &request[28..34];
        let name: String = options[12]
            .unwrap_or_default()
            .iter()
            .copied()
            .filter(|c| c.is_ascii_alphanumeric() || b"-_.".contains(c))
            .map(char::from)
            .collect();
        let name = if name.is_empty() { "*" } else { &name };
        Some(format!(
            "lease {} {:02x}:{:02x}:{:02x}:{:02x}:{:02x}:{:02x} {name}",
            cfg.client, mac[0], mac[1], mac[2], mac[3], mac[4], mac[5],
        ))
    } else {
        None
    };
    Some(Reply { packet, lease })
}

#[cfg(test)]
mod tests {
    use super::*;

    const CFG: Config = Config {
        server: Ipv4Addr::new(10, 77, 77, 2),
        client: Ipv4Addr::new(10, 77, 77, 1),
        netmask: Ipv4Addr::new(255, 255, 255, 252),
    };

    fn request(kind: u8, ciaddr: [u8; 4], options: &[u8]) -> Vec<u8> {
        let mut req = vec![0; 240];
        req[..3].copy_from_slice(&[1, 1, 6]);
        req[4..8].copy_from_slice(&[0x12, 0x34, 0x56, 0x78]);
        req[10] = 0x80;
        req[12..16].copy_from_slice(&ciaddr);
        req[28..34].copy_from_slice(&[2, 0x11, 0x22, 0x33, 0x44, 0x55]);
        req[236..240].copy_from_slice(&COOKIE);
        req.extend_from_slice(&[53, 1, kind]);
        req.extend_from_slice(options);
        req.push(255);
        req
    }

    fn option(packet: &[u8], wanted: u8) -> Option<&[u8]> {
        // Independent packet reader for response assertions.
        let mut i = 240;
        while packet[i] != 255 {
            let code = packet[i];
            i += 1;
            if code == 0 {
                continue;
            }
            let len = packet[i] as usize;
            i += 1;
            if code == wanted {
                return Some(&packet[i..i + len]);
            }
            i += len;
        }
        None
    }

    #[test]
    fn offers_only_the_link_address_and_never_redirects_network_or_dns() {
        let offer = reply(&request(1, [0; 4], &[]), CFG).unwrap();
        let p = offer.packet;
        assert_eq!(p.len(), 300);
        assert_eq!(
            &p[..12],
            &[2, 1, 6, 0, 0x12, 0x34, 0x56, 0x78, 0, 0, 0x80, 0]
        );
        assert_eq!(&p[16..20], &CFG.client.octets());
        assert_eq!(&p[20..24], &CFG.server.octets());
        assert_eq!(&p[28..34], &[2, 0x11, 0x22, 0x33, 0x44, 0x55]);
        assert_eq!(&p[236..240], &COOKIE);
        assert_eq!(option(&p, 53), Some([2].as_slice()));
        assert_eq!(option(&p, 54), Some(CFG.server.octets().as_slice()));
        assert_eq!(option(&p, 1), Some(CFG.netmask.octets().as_slice()));
        assert_eq!(option(&p, 51), Some(LEASE_SECONDS.to_be_bytes().as_slice()));
        assert_eq!(
            option(&p, 58),
            Some((LEASE_SECONDS / 2).to_be_bytes().as_slice())
        );
        assert_eq!(
            option(&p, 59),
            Some((LEASE_SECONDS * 7 / 8).to_be_bytes().as_slice())
        );
        assert_eq!(option(&p, 3), None);
        assert_eq!(option(&p, 6), None);
        assert_eq!(offer.lease, None);
    }

    #[test]
    fn acknowledges_selection_and_renewal_and_preserves_service_lease_log() {
        let select = [
            50, 4, 10, 77, 77, 1, 54, 4, 10, 77, 77, 2, 12, 9, b'b', b'a', b'd', b' ', b'n', b'a',
            b'm', b'e', b'\n',
        ];
        let ack = reply(&request(3, [0; 4], &select), CFG).unwrap();
        assert_eq!(option(&ack.packet, 53), Some([5].as_slice()));
        assert_eq!(&ack.packet[16..20], &CFG.client.octets());
        assert_eq!(
            ack.lease.as_deref(),
            Some("lease 10.77.77.1 02:11:22:33:44:55 badname")
        );
        let renew = reply(&request(3, CFG.client.octets(), &[]), CFG).unwrap();
        assert_eq!(option(&renew.packet, 53), Some([5].as_slice()));
        assert!(renew.lease.unwrap().ends_with(" *"));
    }

    #[test]
    fn rejects_other_addresses_and_servers_but_answers_inform() {
        let nak = reply(&request(3, [0; 4], &[50, 4, 192, 168, 1, 77]), CFG).unwrap();
        assert_eq!(option(&nak.packet, 53), Some([6].as_slice()));
        assert_eq!(&nak.packet[16..20], &[0; 4]);
        assert_eq!(option(&nak.packet, 1), None);
        assert_eq!(nak.lease, None);
        assert!(reply(&request(3, [0; 4], &[54, 4, 192, 168, 1, 1]), CFG).is_none());
        assert!(reply(&request(7, CFG.client.octets(), &[]), CFG).is_none());
        let info = reply(&request(8, CFG.client.octets(), &[]), CFG).unwrap();
        assert_eq!(&info.packet[12..16], &CFG.client.octets());
        assert_eq!(&info.packet[16..20], &[0; 4]);
        assert_eq!(option(&info.packet, 53), Some([5].as_slice()));
        assert_eq!(option(&info.packet, 51), None);
        assert_eq!(info.lease, None);
    }
}
