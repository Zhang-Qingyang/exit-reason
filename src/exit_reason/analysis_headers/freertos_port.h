#pragma once
/* Analysis-only ABI model of the MDK Cortex-M4F FreeRTOS port.
 * Privileged assembler is outside the application termination analysis. */
#include <stdint.h>
typedef uint32_t StackType_t;
typedef long BaseType_t;
typedef unsigned long UBaseType_t;
#if configTICK_TYPE_WIDTH_IN_BITS == TICK_TYPE_WIDTH_16_BITS
typedef uint16_t TickType_t;
#define portMAX_DELAY ((TickType_t)0xffff)
#else
typedef uint32_t TickType_t;
#define portMAX_DELAY ((TickType_t)0xffffffffUL)
#define portTICK_TYPE_IS_ATOMIC 1
#endif
#define portSTACK_GROWTH (-1)
#define portBYTE_ALIGNMENT 8
#define portTICK_PERIOD_MS ((TickType_t)1000 / configTICK_RATE_HZ)
#define portINLINE inline
#define portFORCE_INLINE inline
#define portTASK_FUNCTION_PROTO(name, argument) void name(void *argument)
#define portTASK_FUNCTION(name, argument) void name(void *argument)
#define portENTER_CRITICAL() vPortEnterCritical()
#define portEXIT_CRITICAL() vPortExitCritical()
#define portDISABLE_INTERRUPTS() vPortRaiseBASEPRI()
#define portENABLE_INTERRUPTS() vPortSetBASEPRI(0)
#define portSET_INTERRUPT_MASK_FROM_ISR() ulPortRaiseBASEPRI()
#define portCLEAR_INTERRUPT_MASK_FROM_ISR(mask) vPortSetBASEPRI(mask)
void vPortEnterCritical(void);
void vPortExitCritical(void);
void vPortSetBASEPRI(uint32_t);
void vPortRaiseBASEPRI(void);
uint32_t ulPortRaiseBASEPRI(void);
BaseType_t xPortIsInsideInterrupt(void);
