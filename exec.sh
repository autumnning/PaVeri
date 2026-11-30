yosys -p '
read_verilog /home/link/incremental_rtl_eqy_refactored/data/large/base.v;
rename top gold;

read_verilog /home/link/incremental_rtl_eqy_refactored/data/large/new.v;
rename top gate;

equiv_make gold gate equiv;
hierarchy -top equiv;

equiv_simple;
equiv_status;
'

eqy -f -d equiv_result -v /home/link/incremental_rtl_eqy_refactored/data/large/base.v /home/link/incremental_rtl_eqy_refactored/data/large/new.v