use crate::wire::{Config, reply};
use std::ffi::{CStr, CString};
use std::io::{self, Write};
use std::mem::{self, size_of};
use std::net::{Ipv4Addr, SocketAddrV4, UdpSocket};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::ffi::OsStrExt;

fn check(ret: libc::c_int) -> io::Result<()> {
    if ret < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn set_opt(socket: &UdpSocket, option: libc::c_int, bytes: &[u8]) -> io::Result<()> {
    // The byte slice is live for the duration of setsockopt, which copies the value.
    check(unsafe {
        libc::setsockopt(
            socket.as_raw_fd(),
            libc::SOL_SOCKET,
            option,
            bytes.as_ptr().cast(),
            bytes.len() as libc::socklen_t,
        )
    })
}

fn addr(ip: Ipv4Addr, port: u16) -> libc::sockaddr_in {
    libc::sockaddr_in {
        sin_family: libc::AF_INET as libc::sa_family_t,
        sin_port: port.to_be(),
        sin_addr: libc::in_addr {
            s_addr: u32::from_ne_bytes(ip.octets()),
        },
        sin_zero: [0; 8],
    }
}

fn bind_interface(interface: &CStr, port: u16) -> io::Result<UdpSocket> {
    // Convert only a successfully created, uniquely owned file descriptor.
    let fd = unsafe { libc::socket(libc::AF_INET, libc::SOCK_DGRAM | libc::SOCK_CLOEXEC, 0) };
    check(fd)?;
    let socket = unsafe { UdpSocket::from_raw_fd(fd) };
    set_opt(&socket, libc::SO_REUSEADDR, &1_i32.to_ne_bytes())?;
    socket.set_broadcast(true)?;
    set_opt(
        &socket,
        libc::SO_BINDTODEVICE,
        interface.to_bytes_with_nul(),
    )?;
    let bind_addr = addr(Ipv4Addr::UNSPECIFIED, port);
    // SO_BINDTODEVICE above restricts this otherwise wildcard socket to the cable device.
    check(unsafe {
        libc::bind(
            socket.as_raw_fd(),
            (&raw const bind_addr).cast(),
            size_of::<libc::sockaddr_in>() as libc::socklen_t,
        )
    })?;
    Ok(socket)
}

fn send_from(
    socket: &UdpSocket,
    index: libc::c_int,
    source: Ipv4Addr,
    packet: &[u8],
) -> io::Result<()> {
    let broadcast = SocketAddrV4::new(Ipv4Addr::BROADCAST, 68);
    // Selecting the interface and source explicitly keeps replies sourced from the main
    // USB address even when the interface also has an IPv4 link-local address.
    let sent = unsafe {
        let mut dest = addr(*broadcast.ip(), broadcast.port());
        let mut iov = libc::iovec {
            iov_base: packet.as_ptr().cast_mut().cast(),
            iov_len: packet.len(),
        };
        // Use cmsghdr-aligned storage for one header and one in_pktinfo payload.
        let mut control: [libc::cmsghdr; 2] = mem::zeroed();
        let size = size_of::<libc::in_pktinfo>() as libc::c_uint;
        let space = libc::CMSG_SPACE(size) as usize;
        assert!(space <= size_of::<[libc::cmsghdr; 2]>());
        let mut msg: libc::msghdr = mem::zeroed();
        msg.msg_name = (&raw mut dest).cast();
        msg.msg_namelen = size_of::<libc::sockaddr_in>() as libc::socklen_t;
        msg.msg_iov = &raw mut iov;
        msg.msg_iovlen = 1;
        msg.msg_control = control.as_mut_ptr().cast();
        msg.msg_controllen = space as _;
        let header = libc::CMSG_FIRSTHDR(&msg);
        (*header).cmsg_len = libc::CMSG_LEN(size) as _;
        (*header).cmsg_level = libc::IPPROTO_IP;
        (*header).cmsg_type = libc::IP_PKTINFO;
        libc::CMSG_DATA(header)
            .cast::<libc::in_pktinfo>()
            .write_unaligned(libc::in_pktinfo {
                ipi_ifindex: index,
                ipi_spec_dst: libc::in_addr {
                    s_addr: u32::from_ne_bytes(source.octets()),
                },
                ipi_addr: libc::in_addr { s_addr: 0 },
            });
        libc::sendmsg(socket.as_raw_fd(), &msg, 0)
    };
    if sent < 0 {
        // Matches the old helper: kernel address selection is a fallback. The socket
        // remains bound to the exact device, including for this fallback.
        socket.send_to(packet, broadcast)?;
    }
    Ok(())
}

pub fn run() -> io::Result<()> {
    let invalid = |reason| io::Error::new(io::ErrorKind::InvalidInput, reason);
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    if args.len() != 4 {
        return Err(invalid(
            "usage: deckdisplay-dhcp <interface> <server_ip> <client_ip> <netmask>",
        ));
    }
    if args[0].as_bytes().len() >= libc::IFNAMSIZ {
        return Err(invalid("interface name is too long"));
    }
    let interface =
        CString::new(args[0].as_bytes()).map_err(|_| invalid("invalid interface name"))?;
    let ip = |i: usize| {
        args[i]
            .to_str()
            .and_then(|s| s.parse::<Ipv4Addr>().ok())
            .ok_or_else(|| invalid("invalid IPv4 address"))
    };
    let cfg = Config {
        server: ip(1)?,
        client: ip(2)?,
        netmask: ip(3)?,
    };
    // Read the interface index once. The existing supervisor restarts the helper
    // whenever the cable device changes, even when the new device reuses its name.
    let index = unsafe { libc::if_nametoindex(interface.as_ptr()) };
    if index == 0 {
        return Err(io::Error::last_os_error());
    }
    let socket = bind_interface(&interface, 67)?;
    let mut log = io::stdout().lock();
    writeln!(
        log,
        "serving {} on {}",
        cfg.client,
        interface.to_string_lossy()
    )?;
    log.flush()?;
    let mut request = [0; 2048];
    loop {
        let size = match socket.recv_from(&mut request) {
            Ok((size, _)) => size,
            Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
            Err(err) => return Err(err),
        };
        if let Some(answer) = reply(&request[..size], cfg) {
            send_from(&socket, index as libc::c_int, cfg.server, &answer.packet)?;
            if let Some(lease) = answer.lease {
                writeln!(log, "{lease}")?;
                log.flush()?;
            }
        }
    }
}
