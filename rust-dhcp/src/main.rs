#[cfg(target_os = "linux")]
mod linux;
#[cfg(any(test, target_os = "linux"))]
mod wire;

fn main() {
    if std::env::args_os()
        .nth(1)
        .is_some_and(|arg| arg == "--version")
    {
        println!("{}", include_str!("../../VERSION").trim());
        return;
    }
    #[cfg(target_os = "linux")]
    if let Err(err) = linux::run() {
        eprintln!("deckdisplay-dhcp: {err}");
        std::process::exit(1);
    }
    #[cfg(not(target_os = "linux"))]
    {
        eprintln!("deckdisplay-dhcp: this helper runs on Linux only");
        std::process::exit(1);
    }
}
