# Winit adapters for the qubit registry

These are third-party crates from crates.io. The published SolidCraft egui family
uses them with its matching patched winit. The release generator selects these
manifests and rewrites their winit dependency when preparing the release.

| Crate | Version | Source commit | SHA-256 of crates.io archive | License |
| --- | --- | --- | --- | --- |
| accesskit_winit | 0.34.1 | [ce8164ba9299](https://github.com/AccessKit/accesskit/tree/ce8164ba92995cfa86005b6259115e08c8244253/adapters/winit) | `ee96dd150375c05912d8a473f98c2fb155fb3234fac88292d396548a2460fa77` | Apache-2.0 |
| glutin-winit | 0.5.0 | [0811b6c75333](https://github.com/rust-windowing/glutin/tree/0811b6c753334f1681c7db8a48e407596cfa9366/glutin-winit) | `85edca7075f8fc728f28cb8fbb111a96c3b89e930574369e3e9c27eb75d3788f` | MIT |

These copies retain their upstream source and normalized Cargo manifests, with a
standalone workspace added to each manifest. AccessKit's Apache license is from
the source commit. The glutin adapter includes the license from its crate archive.
