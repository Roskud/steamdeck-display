//! One-time provisioning in a clean disposable Windows VM. See docs/vdd-audit.md.
//! The verified implementation is the same one used by the production installer.

#[cfg(windows)]
fn main() -> deckdisplay::vdd_setup::Result<()> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    if args.len() != 2 || args[0] != "--install-in-disposable-vm" {
        return Err("Usage on x64: vdd_lab --install-in-disposable-vm <package-directory>".into());
    }
    let installed = deckdisplay::vdd_setup::install_package(std::path::Path::new(&args[1]), true)?;
    if installed.reboot {
        return Err("Restart the VM before verification".into());
    }
    println!(
        "Installer finished for {}. Verify the adapter and SDR mode before testing.",
        installed.instance_id
    );
    Ok(())
}

#[cfg(not(windows))]
fn main() {
    eprintln!("Windows x64 disposable VM required");
    std::process::exit(1);
}
