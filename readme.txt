exit-reason是一个用于小型软件项目的辅助工具。

这个工具围绕程序的“主动退出”展开。更具体的说，exit-reason试图将程序的主动退出行为约束到一组预先定义的、结构化的退出原因清单，并通过提供退出SDK，配合相应的编程规范（例如禁止使用syscall、动态执行等特性，禁止绕过SDK直接退出等），让程序的主动退出可以审计、甚至被统计（例如连续运行100次统计各退出原因的占比）。同时，exit-reason提供基于AST的自动检查程序，能够自动审查程序中是否存在绕过SDK的主动退出行为。

这个工具产生于我个人开发的一个机器人导航项目。调试过程中，有的时候我会突然发现车不动了，此时的原因可能是“ICP配准有问题导致定位丢失”，也可能只是“串口线断了”。没有exit-reason之前，这两种层级完全不同的行为表现出来的外部结果是相同的：程序退出，底盘停止运动。排查问题的线索只有ROS日志（但是系统一般一次运行就会产生上千行甚至上万行日志，在大量无关日志中找到问题原因是个非常坐牢，也很消耗token的苦差事）。有了exit-reason之后就能一眼看出问题原因。exit-reason另一个重要的用途是进行失败模式分析。因为导航系统非常复杂，“导不到目标点”的原因可能有很多种，如果程序的退出原因是一个机器可读的、可统计的明确指标，就可以进行自动化测试（就是上文说的，连续运行若干次次统计各退出原因的占比），从而判断各个子系统的可靠性。（而不是花很多时间人工测试，再一直从机器日志里手动分析原因）

在2026年的背景下，exit-reason还有一个作用，就是约束AI工具的防御性编程。Agent进行防御性编程的目的大多数是为了增强系统的稳定性，但在实践中，很多时候反而降低了系统的可用性，因为高度防御性的系统会对非法输入过分敏感，导致大多数时候这种系统完全不可用（输入一旦不符合某个一万年触发不了一次的边界条件，就会拒绝启动，或者在运行时直接退出）。有的AI会主张“这种系统在工作的时候的确很稳定”，但是让这个系统开始工作会很难。

exit-reason试图把“增加系统的退出路径”变成一种需要用户审批的明确事项（如果AI工具增加一条未经过用户审批的退出路径，大概率会在“违反编程规范”和“触发exit-reason的AST检查”中选一个），并为用户调整系统的防御性提供一个可以直接指称的对象。例如，有了exit-reason之后，我就可以直接告诉AI“去掉HOST_STATE_TIMEOUT这个退出路径”（而不是直接古法阅读代码，甚至需要AI工具来告诉我“原来系统在这个情况下会退出”）。

以下内容由GPT-6.1-Sol(high)生成。

一、主动退出指什么

这里的“退出”不只指结束进程，也包括取消一个任务、撤销控制授权、拒绝一次请求等由程序明确决定“不再继续”的行为。程序仍然运行，导航任务也可能已经退出。因此，exit-reason记录的是某个操作为什么结束，以及结束发生在哪个层级。

用户按Ctrl+C、操作系统终止进程、内存错误导致崩溃等不属于本工具主要约束的主动退出。不过，程序主动发送信号、主动抛出KeyboardInterrupt，仍然属于程序指定的行为，需要检查。

退出原因也不一定是故障的根本原因。例如，“定位状态异常导致导航授权撤销”说明了停止的直接原因；至于定位为什么异常，仍然需要结合现场数据分析。

二、工具由什么组成

当前版本为0.3.0，主要包括退出原因清单、运行时SDK和静态检查器。清单由使用者维护，SDK负责把原因和动作关联起来，检查器负责检查代码是否遵守约定。exit-reason不替业务系统决定什么情况下应该停止。

清单使用JSON。每个原因有一个稳定的ID，以及scope、outcome、description和可选的effects。scope表示作用范围，例如process、task、operation、request；outcome表示结果，例如stopped、canceled、rejected。description是供人阅读的说明，effects声明这个ID允许关联的操作，例如process.exit或operation.canceled。

原因ID应该对应一个明确的决定。同一原因可以在多处复用，但不要把所有失败都归入一个通用ID，否则虽然记录形式统一，仍然无法区分系统为什么停止。

三、安装

Python要求3.10或以上。普通运行时不需要安装AST解析依赖。在exit-reason仓库根目录执行：

    python -m pip install .

需要使用检查器时执行：

    python -m pip install '.[check]'

如果还需要检查C/C++，再执行一次：

    python -m exit_reason setup-checker

这个命令会下载并校验固定版本的Clang内建头文件和OpenMP头文件，解压到~/.cache/exit-reason/clang-18，不修改系统安装。首次准备需要联网，并依赖dpkg-deb；当前这套准备流程主要面向Linux开发环境。项目本身的编译器、系统头文件和第三方依赖仍需自行准备。

工程中建议固定exit-reason版本和依赖文件的哈希。不要让一次普通构建顺便升级检查器，否则同一份源码可能因工具版本不同得到不同结果。

四、一个最小的Python示例

下面三个文件放在同一个目录中。先创建catalog.json：

    {
      "schema_version": 1,
      "catalog_version": "1",
      "reasons": {
        "APP_STOPPED": {
          "scope": "process",
          "outcome": "stopped",
          "description": "应用按既定流程结束运行",
          "effects": ["process.exit"]
        }
      }
    }

然后创建app.py：

    import sys
    from exit_reason import Recorder

    exits = Recorder("catalog.json", "example", directory="./exit-events")

    def main():
        try:
            exits.run("APP_STOPPED", sys.exit, 0)
        finally:
            exits.close()

    if __name__ == "__main__":
        main()

run先记录原因，再调用传入的动作，参数和返回值按原样传递。单独调用record只是在记录一条事件，不会为后续裸写的sys.exit提供许可。

最后创建check.json：

    {
      "root": ".",
      "catalog": "catalog.json",
      "owned": {"roots": ["."]},
      "python": {
        "paths": ["app.py"],
        "low_level": true,
        "callbacks": true,
        "boundaries": {
          "process.exit": ["app.main"],
          "process.signal": [],
          "process.replace": [],
          "process.external_signal": []
        }
      }
    }

这个配置把进程退出限制在app.main中，并禁止上述其他进程控制操作。Python函数名采用“文件名.类名.函数名”的形式；模块顶层代码使用文件名，不带.py后缀。boundaries中空列表表示不允许任何函数执行该操作，未列出的操作则没有这一层位置限制，仍会接受其他已有规则的检查。

在示例目录执行：

    python -m exit_reason check --config check.json
    python app.py
    python -m exit_reason show ./exit-events

检查器正常完成且没有违规时返回0，发现违规时返回1。若把示例中的run调用改成直接sys.exit，检查器就会报告未受约束的退出。

五、接入现有代码

实际接入时，先列出已有的退出决定，给它们分配原因ID，再把真正执行结束动作的位置集中到少数入口。普通业务函数负责报告失败，任务或进程的管理代码决定失败是否应当导致退出。不要让某个底层库因为加载失败就直接结束整个进程。

Python的常用接口包括record、run、result、exception和guard。record记录事件；run记录后执行动作；result记录后返回指定值，适合受检查任务入口的返回路径；exception返回带原因ID的异常，需要调用方显式raise，例如：

    raise exits.exception("INPUT_INVALID", "输入数据缺少时间戳")

这个例子需要先在清单中登记INPUT_INVALID。直接构造ReasonError也能携带ID，但构造本身不会写入Recorder记录。带原因的异常是否应当结束任务，仍由外层处理逻辑决定。

guard用于线程和同步回调入口：

    callback = exits.guard("CALLBACK_FAILED", handle_message, handle_error)

执行时会把原有参数交给handle_message。如果它抛出Exception，SDK记录原因，再调用handle_error(error, 原有参数)。恢复函数应返回回调原本需要的结果。恢复函数再次抛出普通异常时，SDK记录handler_error并返回None。KeyboardInterrupt和SystemExit不会被这个guard吞掉；协程中的异常也不能靠这个同步包装自动处理。

guard不会授权回调内部随意退出。真正的结束动作仍然需要经过run等规定接口，并满足退出边界的限制。

C++提供头文件exit_reason.hpp，使用C++17。可以从Python安装包中找到头文件目录：

    python -c "from pathlib import Path; import exit_reason; print(Path(exit_reason.__file__).parent / 'include')"

将这个目录加入编译器的include路径。常用接口与Python相近，例如：

    #include <exit_reason.hpp>
    #include <stdexcept>

    void load_input() {
      exit_reason::fail<std::runtime_error>("INPUT_INVALID", "missing timestamp");
    }

fail记录原因并抛出异常；run记录后执行动作；result记录后返回值；exit_process记录后调用std::exit。guard捕获标准异常及其他C++异常，交给指定的失败处理函数，要求该函数为noexcept，并与原回调具有兼容的返回类型。

C++运行时主要向stderr输出NAV_EXIT和原因ID，不会自动生成Python Recorder那样的完整JSON快照。清单中的中文说明可以在日志消费端补充。C项目和固件需要通过项目自己的适配函数接入，目前没有同等形式的纯C运行时SDK。

Shell可以通过命令包装已有动作：

    python -m exit_reason exec --catalog catalog.json --directory ./exit-events --code APP_STOPPED -- true

exec先记录原因，再运行--之后的命令，并传回其退出状态；示例中的true可以替换成实际命令。单独记录事件使用emit。包内runtime.bash还提供reason_exit和reason_status，使用时需要配置EXIT_REASON_CATALOG与EXIT_REASON_DIR。结束其他进程或停止服务，还需要在检查配置中批准对应脚本。

六、配置检查范围

owned.roots列出工程自有源码所在的目录，owned.exclude排除外部依赖等无需检查的内容。自动发现会覆盖Python、C/C++、Shell，以及有限的JavaScript、CMake和GitHub Actions脚本。建议把自有源码都放进扫描范围，使新加文件也会进入检查。

最小示例中的python.paths显式指定了app.py。实际工程可改用owned.roots扫描src、scripts等目录。root相对于检查配置所在目录解析，catalog默认相对于root解析；设置catalog_relative_to_config为true后，catalog改为相对于配置所在目录解析。

Python内置识别sys.exit、os._exit、发送信号等操作。项目自己的取消目标、撤销授权和停止节点等接口，需要通过python.sinks声明对应的effect。用protected_writes登记会结束任务的状态写入，用terminal_entries登记结束时必须报告原因的任务入口。普通函数的每个return不会自动被当成退出。

对外部API和间接调用，检查器只能依据它已经理解的行为进行分析。确有需要的适配函数可以配置adapters或callback_models，并用源码指纹锁定经过审查的实现。函数改变后应重新审查其行为，再更新指纹；不要把更新指纹当成消除检查错误的常规操作。

同样，退出原因清单、允许的执行边界、扫描排除项和依赖模型都属于需要审查的配置。任意修改这些配置，也就能改变检查器允许什么。

七、检查C/C++和固件

C/C++检查依赖真实的编译配置。使用CMake的工程可以在配置或构建时开启CMAKE_EXPORT_COMPILE_COMMANDS，再在检查配置中加入：

    "c": {
      "compile_commands": ["build/compile_commands.json"],
      "low_level": true,
      "callbacks": true,
      "boundaries": {
        "process.exit": ["main"],
        "node.shutdown": [],
        "process.signal": []
      },
      "terminal_entries": ["main"]
    }

这是顶层配置中的一个字段，不是独立的JSON配置文件。应根据真实入口调整边界，并将SDK头文件路径加入工程构建。受检查的main返回值也需要通过result等接口携带原因。

检查器使用libclang读取AST，编译参数中的宏、include路径和源文件变体会影响检查结果。修改头文件后，应先更新相关构建产物，避免检查旧的安装头文件。缺失编译数据库、无法解析或缺少自有源码覆盖时，应修复环境或配置，不能视为检查通过。

对固件，可以登记项目自身的退出枚举、状态写入和适配函数。当前MDK工程读取功能针对已经实现的Cortex-M7目标配置，不能直接套到任意MCU工程。固件本身不需要运行Python，检查器在开发机或CI中执行。

八、运行检查和接入CI

完整检查命令：

    python -m exit_reason check --config check.json

只运行不依赖C/C++编译配置的源码检查：

    python -m exit_reason check --config check.json --phase source

source阶段会跳过C/C++检查，不能代替完整检查。可以在CI中先运行source阶段，再构建项目、生成编译数据库，最后运行完整检查。

加--json可以获得机器可读的检查结果，进度仍输出到stderr；加--quiet可以关闭进度。原生代码解析可能需要数分钟，终端会显示当前处理的文件和耗时。

常见报告包括ER_REASON（原因ID未登记或无法解析）、ER_UNCONTROLLED（操作没有合法的原因边界）、ER_BOUNDARY（执行位置未获允许）、ER_CALLBACK（已识别的回调入口缺少异常保护）、ER_LOW_LEVEL（使用了被禁止的底层能力）、ER_MODEL_CHANGED（经过审查的实现发生变化），以及ER_COVERAGE和ER_PARSE等覆盖或解析问题。

Python使用内置AST，C/C++使用libclang，Shell等语法使用tree-sitter。各语言支持程度不同，JavaScript和CMake目前主要检查明确的终止语法，没有与Python同等完整的调用分析和运行时接口。

九、查看退出记录

Python Recorder会保存组件名、进程实例、原因ID、说明、作用范围、结果、时间、subject_id和evidence。subject_id可以关联一次导航请求，evidence保存触发条件的现场值。incident_id和caused_by可以把同一次故障中不同组件的事件关联起来，需要调用方主动传递这些关联信息。

查看指定目录中的快照：

    python -m exit_reason show ./exit-events
    python -m exit_reason show ./exit-events --json

Recorder默认在内存中保留最近32条事件。指定directory后，由后台线程异步写入JSON快照；journal=True时，还会向stderr输出带NAV_EXIT前缀的JSON事件。快照是有限历史，不是永久审计日志。长期统计应另外收集事件，记录测试次数、成功结果和场景，并按请求或故障关联信息去重，避免把一次故障引起的多条退出记录算成多次失败。

退出动作不会等待日志写盘。需要在正常收尾时调用flush或close，提高记录持久化的机会。日志输出失败会记录诊断信息，但不应阻止既定动作；断电、强制结束或短时间内产生大量事件时，记录仍可能丢失。

Python项目还可以使用project_recorder(__file__, 组件名)，向上查找config/exit-reasons.json。EXIT_REASON_CATALOG和EXIT_REASON_DIR可指定清单和输出目录；现有机器人项目使用的NAV_EXIT_CATALOG和NAV_EXIT_DIR也受支持，并且优先于前两个环境变量。

十、检查通过意味着什么

exit-reason检查的是约定范围内的代码是否遵守退出规范。它依赖明确的源码范围、可解析的调用形式、真实编译配置，以及经过审查的外部依赖模型。新框架的任务结束方式、新的间接调用形式或新的语言特性，可能需要额外建模。

尤其需要区分“新增退出原因或执行位置”和“给已有退出增加一个条件”。后者如果复用已有ID和已允许的入口，仍可能通过检查。是否接受这个条件，需要代码审查和测试；工具本身没有用户审批系统。把清单和边界配置纳入审批流程，才能让这些约束持续有效。

这套规范也不判断退出是否合理，更不判断一次导航是否真的到达目标。它让主动结束的决定有名字、有范围、有记录，并让一部分违反约定的实现可以在提交之前自动暴露。至于系统是否正确完成任务，仍由业务测试和现场验证回答。
