---
name: "overview"
description: "Classroom chat system on Alibaba Cloud ECS — purpose, architecture, current server/firewall state, and next steps"
---

## Purpose & architecture

- Building a classroom chat system that allows communication between classmates
- Architecture: TCP socket client/server model
- Server: Alibaba Cloud ECS instance acting as the central server
- Clients: a 6818 development board and/or an Ubuntu virtual machine

## Current state

- ECS instance is confirmed running — Windows Server 2022 Datacenter Edition, 2-core CPU / 2 GiB RAM, with a public IP assigned
- Accessed the server via Alibaba Cloud's built-in VNC-based management terminal (Workbench); left at the Windows lock screen awaiting login at the end of the last session
- Security group already has ports 80, 443, 3389, and 22 open
- Port 8888 still needs to be added as a custom inbound rule in the security group
- Windows Defender Firewall also needs a corresponding inbound rule for port 8888
- Pending security issue: an existing RDP rule allows access from 0.0.0.0/0 (any source) — flagged as a risk and recommended for deletion

## On the horizon

- Choose a final server implementation — no decision made yet; options under consideration: a ready-made open-source tool (e.g. Rocket.Chat), a custom Node.js/Socket.io implementation, or a third-party platform
- Complete firewall and security group configuration for port 8888
- Deploy and test the chat server so classmates can connect as clients

## Tools & resources

- Alibaba Cloud ECS (Windows Server 2022 Datacenter Edition)
- Alibaba Cloud management console with Workbench (VNC-based remote terminal)
- Potential server stack: Node.js/Socket.io, or open-source tools like Rocket.Chat
- Client environments: 6818 development board, Ubuntu virtual machine

## Ways of working

- Strongly prefers step-by-step instructions delivered one concrete step at a time, with explicit location guidance for each action (e.g. exactly where to click or navigate in a UI)
