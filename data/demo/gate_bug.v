// Optional negative control: intentionally inequivalent local edit.
module top (
    input  wire [7:0] a,
    input  wire [7:0] b,
    input  wire [7:0] c,
    output wire [7:0] y_keep,
    output wire [7:0] y_edit
);
    wire [7:0] keep_sum;
    wire [7:0] edit_x;

    assign keep_sum = a + b;
    assign y_keep   = keep_sum + c;

    assign edit_x = b & c; // intentionally not equivalent to b ^ c
    assign y_edit = edit_x + 8'd1;
endmodule
