//! Usage: `quinn-client ADDRESS ROOT.PEM [update | follow | resume | TASK BYTES]`. It does what `interop/client`
//! does: see there.

use std::{error::Error, fs::File, io::BufReader, sync::Arc, time::{Duration, Instant}};

use quinn::{ClientConfig, Connection, Endpoint, TransportConfig, crypto::rustls::QuicClientConfig, rustls};

type Outcome = Result<(), Box<dyn Error + Send + Sync>>;

#[tokio::main]
async fn main() -> Outcome {
    let args = std::env::args().skip(1).collect::<Vec<_>>();
    let (address, root) = (args.first().ok_or("no address")?, args.get(1).ok_or("no root")?);
    let mode = args.get(2).map_or("", String::as_str);
    let mut roots = rustls::RootCertStore::empty();
    for certificate in rustls_pemfile::certs(&mut BufReader::new(File::open(root)?)) {
        roots.add(certificate?)?;
    }
    #[allow(deprecated)]
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let mut tls = rustls::ClientConfig::builder_with_provider(provider)
        .with_protocol_versions(&[&rustls::version::TLS13])?
        .with_root_certificates(roots)
        .with_no_client_auth();
    tls.alpn_protocols = vec![b"echo".to_vec()];
    let mut config = ClientConfig::new(Arc::new(QuicClientConfig::try_from(tls)?));
    config.transport_config(Arc::new(TransportConfig::default()));
    let mut endpoint = Endpoint::client("127.0.0.1:0".parse()?)?;
    endpoint.set_default_client_config(config);

    let connection = endpoint.connect(address.parse()?, "localhost")?.await?;
    // The server says whether it takes a ticket: rustls doesn't.
    let connection = if mode == "resume" {
        work(&connection, b'e', 5).await?;
        // One that was lost comes again within this time.
        tokio::time::sleep(Duration::from_secs(1)).await;
        connection.close(0u32.into(), b"until later");
        endpoint.connect(address.parse()?, "localhost")?.await?
    } else {
        connection
    };
    if mode == "update" || mode == "follow" {
        work(&connection, b'e', 5).await?;
        if mode == "update" {
            connection.force_key_update();
        }
    }
    let (task, bytes) = match args.get(3) {
        Some(bytes) => (mode, bytes.parse()?),
        None => ("echo", 5),
    };
    let start = Instant::now();
    work(&connection, task.as_bytes()[0], bytes).await?;
    let us = start.elapsed().as_micros().max(1);
    println!("{task} of {bytes} bytes done in {} ms, {} MB/s", us / 1000, bytes as u128 / us);
    connection.close(0u32.into(), b"done");
    endpoint.wait_idle().await;
    Ok(())
}

fn pattern(size: usize) -> Vec<u8> {
    (0..size).map(|i| (i ^ i >> 8 ^ i >> 16) as u8).collect()
}

async fn work(connection: &Connection, kind: u8, bytes: usize) -> Outcome {
    let mut request = vec![kind];
    let reply = match kind {
        b'd' => {
            request.extend((bytes as u64).to_be_bytes());
            pattern(bytes)
        }
        b'e' => {
            request.extend(pattern(bytes));
            request.clone()
        }
        _ => {
            request.extend(pattern(bytes));
            (bytes as u64).to_be_bytes().to_vec()
        }
    };
    let (mut send, mut recv) = connection.open_bi().await?;
    let sending = tokio::spawn(async move {
        let sent = send.write_all(&request).await;
        let _ = send.finish();
        sent
    });
    let got = recv.read_to_end(reply.len() + 1).await?;
    sending.await??;
    if got != reply { Err(format!("a wrong reply of {} bytes", got.len()).into()) } else { Ok(()) }
}
