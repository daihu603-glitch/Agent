---
name: stm32-basic
description: stm32_basic.ioc (STM32F103C8Tx, CubeMX + HAL) pin setup: KEY1 PB12, KEY2 PB13, RELAY PC14, using EXTI interrupt for KEY1
aliases: [stm32_basic, key1 控制继电器, 继电器]
---

- project stm32_basic.ioc on STM32F103C8Tx, configured in CubeMX (HAL)
- KEY1 on PB12, KEY2 on PB13 (Input, Pull-up), RELAY on PC14 (Output Push Pull), also LED13 on PC13, BUZZER on PB9, DHT22_DATA on PC15
- wants KEY1 to control the relay on PC14; going with the external interrupt (EXTI) method
